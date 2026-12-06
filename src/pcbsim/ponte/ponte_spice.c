/* Ponte em C entre a libngspice e a co-simulação do pcbsim (cosim.py).
 *
 * A libngspice chama GetVSRCData (valor de cada fonte `external`) em cada iteração de
 * Newton de cada ponto, GetSyncData duas vezes por ponto e SendData uma vez por ponto.
 * Em Python cada chamada custava ~1 µs de ctypes mais o GIL, mais do que o próprio
 * ngspice a resolver o ponto. Aqui ficam em C: o fio do ngspice nunca entra no Python
 * durante o transitório. O Python só escreve os valores das fontes (ponte_fonte), deixa
 * andar até ao fim do passo (ponte_lancar/ponte_esperar) e lê as amostras (ponte_ler).
 *
 * Não muda nada no cálculo: as mesmas fontes, os mesmos passos e as mesmas regras do
 * `_sinc` do cosim.py (o teste compara as duas). Sem dependências além da libc/pthread.
 * Compila-se com `cc -O2 -shared -fPIC -pthread` (ponte.py).
 */
#include <math.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <errno.h>
#include <sys/time.h>
#include <time.h>

#define MAX_FONTES 256
#define MAX_SONDAS 32
#define MAX_NOME 128

/* Estruturas da libngspice (sharedspice.h). */
typedef struct { char *name; double creal; double cimag; bool is_scale; bool is_complex; } vecvalues;
typedef struct { int veccount; int vecindex; vecvalues **vecsa; } vecvaluesall;
typedef int (*send_data_py)(vecvaluesall *, int, int, void *);
typedef int (*get_vsrc_py)(double *, double, char *, int, void *);
typedef int (*get_sync_py)(double, double *, double, int, int, int, void *);

typedef struct {
    double *t, *v;
    int cap, ini, n;
} anel;

static struct {
    pthread_mutex_t m;
    pthread_cond_t andar;   /* o ngspice espera aqui pelo fim do passo seguinte */
    pthread_cond_t chegou_c; /* o Python espera aqui que o ngspice chegue ao fim do passo */
    int ativa;              /* há uma co-simulação: as chamadas são tratadas aqui */
    int parar;
    int chegou;
    double limite, t, fino_ate, passo_max, janela_fina, desligado;
    /* fontes */
    int nfontes;
    char nome_fonte[MAX_FONTES][MAX_NOME];
    const char *ptr_fonte[MAX_FONTES]; /* endereço do nome que o ngspice passa (cache) */
    double valor[MAX_FONTES];
    /* sondas */
    int nsondas;
    char nome_sonda[MAX_SONDAS][MAX_NOME];
    double ultimo[MAX_SONDAS];
    int tem_ultimo[MAX_SONDAS];
    anel amostras[MAX_SONDAS];
    int indice[MAX_SONDAS]; /* posição da sonda no vetor do ngspice (-1 = não está) */
    int i_tempo;
    int mapa_ok;
    int cap_amostras;
    /* Fora de uma co-simulação com a ponte (o `correr` do spice.py, ou a co-simulação em
     * Python com PCBSIM_PONTE=0), as chamadas passam para as funções do Python. */
    send_data_py py_dados;
    get_vsrc_py py_fonte;
    get_sync_py py_sinc;
} P = { PTHREAD_MUTEX_INITIALIZER, PTHREAD_COND_INITIALIZER, PTHREAD_COND_INITIALIZER };

/* --- uso pelo Python ------------------------------------------------------------------ */

void ponte_definir_py(send_data_py dados, get_vsrc_py fonte, get_sync_py sinc) {
    P.py_dados = dados; P.py_fonte = fonte; P.py_sinc = sinc;
}

void ponte_iniciar(double passo_max, double janela_fina, double desligado, int cap_amostras) {
    pthread_mutex_lock(&P.m);
    for (int k = 0; k < P.nsondas; k++) { free(P.amostras[k].t); free(P.amostras[k].v); }
    memset(P.amostras, 0, sizeof P.amostras);
    P.nfontes = P.nsondas = 0;
    P.parar = 0; P.chegou = 0;
    P.limite = 0; P.t = 0;
    P.passo_max = passo_max; P.janela_fina = janela_fina; P.desligado = desligado;
    P.fino_ate = janela_fina; /* começa fino */
    P.mapa_ok = 0; P.i_tempo = -1;
    P.cap_amostras = cap_amostras;
    P.ativa = 1;
    pthread_mutex_unlock(&P.m);
}

/* Solta o ngspice (antes do bg_halt): deixa de esperar no fim dos passos. */
void ponte_parar(void) {
    pthread_mutex_lock(&P.m);
    P.parar = 1;
    pthread_cond_broadcast(&P.andar);
    pthread_mutex_unlock(&P.m);
}

/* Depois do bg_halt: as chamadas voltam para o Python. */
void ponte_desativar(void) {
    pthread_mutex_lock(&P.m);
    P.ativa = 0;
    P.parar = 1;
    P.chegou = 1;
    pthread_cond_broadcast(&P.andar);
    pthread_cond_broadcast(&P.chegou_c);
    pthread_mutex_unlock(&P.m);
}

static int achar_fonte(const char *nome) {
    for (int k = 0; k < P.nfontes; k++)
        if (strcasecmp(P.nome_fonte[k], nome) == 0) return k;
    return -1;
}

/* Muda o valor de uma fonte (cria-a se for nova). Devolve 1 se mudou. */
int ponte_fonte(const char *nome, double valor) {
    pthread_mutex_lock(&P.m);
    int k = achar_fonte(nome), mudou = 0;
    if (k < 0 && P.nfontes < MAX_FONTES && strlen(nome) < MAX_NOME) {
        k = P.nfontes++;
        strcpy(P.nome_fonte[k], nome);
        P.ptr_fonte[k] = NULL;
        P.valor[k] = P.desligado;
        mudou = 1;
    }
    if (k >= 0) {
        if (P.valor[k] != valor) mudou = 1;
        P.valor[k] = valor;
        if (mudou && P.fino_ate < P.limite + P.janela_fina) P.fino_ate = P.limite + P.janela_fina;
    }
    pthread_mutex_unlock(&P.m);
    return mudou;
}

int ponte_sonda(const char *no) {
    pthread_mutex_lock(&P.m);
    int k = -1;
    for (int j = 0; j < P.nsondas; j++)
        if (strcasecmp(P.nome_sonda[j], no) == 0) k = j;
    if (k < 0 && P.nsondas < MAX_SONDAS && strlen(no) < MAX_NOME) {
        k = P.nsondas++;
        strcpy(P.nome_sonda[k], no);
        P.amostras[k].cap = P.cap_amostras;
        P.amostras[k].t = malloc(sizeof(double) * P.cap_amostras);
        P.amostras[k].v = malloc(sizeof(double) * P.cap_amostras);
        P.amostras[k].ini = P.amostras[k].n = 0;
        P.tem_ultimo[k] = 0;
        P.mapa_ok = 0;
    }
    pthread_mutex_unlock(&P.m);
    return k;
}

void ponte_lancar(double t1) {
    pthread_mutex_lock(&P.m);
    P.chegou = 0;
    if (t1 > P.limite) P.limite = t1;
    pthread_cond_broadcast(&P.andar);
    pthread_mutex_unlock(&P.m);
}

/* Espera que o ngspice chegue ao fim do passo lançado. 1 = chegou, 0 = timeout. */
int ponte_esperar(double timeout_s) {
    struct timeval agora;
    gettimeofday(&agora, NULL);
    double fim = agora.tv_sec + agora.tv_usec * 1e-6 + timeout_s;
    struct timespec ts = { (time_t)fim, (long)((fim - floor(fim)) * 1e9) };
    pthread_mutex_lock(&P.m);
    int r = 0;
    while (!P.chegou) {
        r = pthread_cond_timedwait(&P.chegou_c, &P.m, &ts);
        if (r == ETIMEDOUT) break;
    }
    int ok = P.chegou;
    pthread_mutex_unlock(&P.m);
    return ok;
}

/* O fio de fundo do ngspice acabou: acordar quem espera. */
void ponte_fim(void) {
    pthread_mutex_lock(&P.m);
    P.chegou = 1;
    pthread_cond_broadcast(&P.chegou_c);
    pthread_mutex_unlock(&P.m);
}

double ponte_tempo(void) { return P.t; }

/* Última tensão de uma sonda; 0 se ainda não há. */
int ponte_ultimo(int k, double *v) {
    pthread_mutex_lock(&P.m);
    int ok = k >= 0 && k < P.nsondas && P.tem_ultimo[k];
    if (ok) *v = P.ultimo[k];
    pthread_mutex_unlock(&P.m);
    return ok;
}

int ponte_n_amostras(int k) {
    pthread_mutex_lock(&P.m);
    int n = (k >= 0 && k < P.nsondas) ? P.amostras[k].n : 0;
    pthread_mutex_unlock(&P.m);
    return n;
}

/* Copia até `max` amostras da sonda k (as mais antigas primeiro) e esquece-as. */
int ponte_ler(int k, double *t, double *v, int max) {
    pthread_mutex_lock(&P.m);
    int n = 0;
    if (k >= 0 && k < P.nsondas) {
        anel *a = &P.amostras[k];
        n = a->n < max ? a->n : max;
        for (int j = 0; j < n; j++) {
            int i = (a->ini + j) % a->cap;
            t[j] = a->t[i];
            v[j] = a->v[i];
        }
        a->ini = (a->ini + n) % a->cap;
        a->n -= n;
    }
    pthread_mutex_unlock(&P.m);
    return n;
}

/* --- chamadas da libngspice (no fio de fundo dela) ------------------------------------- */

int ponte_get_vsrc(double *tensao, double t, char *nome, int id, void *user) {
    if (!P.ativa) {
        if (P.py_fonte) return P.py_fonte(tensao, t, nome, id, user);
        *tensao = 0.0;
        return 0;
    }
    /* Sem cadeado: um double escrito pelo Python lê-se inteiro (como no Python com o GIL);
     * as fontes só mudam entre passos, com o ngspice parado no GetSyncData. */
    int n = P.nfontes;
    for (int k = 0; k < n; k++)
        if (P.ptr_fonte[k] == nome) { *tensao = P.valor[k]; return 0; }
    pthread_mutex_lock(&P.m);
    int k = achar_fonte(nome ? nome : "");
    if (k >= 0) { P.ptr_fonte[k] = nome; *tensao = P.valor[k]; }
    else *tensao = P.desligado;
    pthread_mutex_unlock(&P.m);
    return 0;
}

int ponte_get_sync(double t, double *dt, double dt_antes, int refazer, int id, int onde, void *user) {
    if (!P.ativa) return P.py_sinc ? P.py_sinc(t, dt, dt_antes, refazer, id, onde, user) : 0;
    pthread_mutex_lock(&P.m);
    if (t >= P.limite - 1e-12 && P.t < t - 1e-15 && !P.parar) {
        /* O ngspice chama isto duas vezes por ponto, e o ponto de `t` só chega (SendData)
         * entre as duas: parar na segunda, para o último ponto do passo já cá estar. */
        pthread_mutex_unlock(&P.m);
        return 0;
    }
    while (t >= P.limite - 1e-12 && !P.parar) {
        P.chegou = 1;
        pthread_cond_broadcast(&P.chegou_c);
        pthread_cond_wait(&P.andar, &P.m);
    }
    if (t < P.fino_ate && *dt > P.passo_max) *dt = P.passo_max; /* perto de uma mudança: passo fino */
    if (t + *dt > P.limite) { /* o último ponto do passo cai no fim dele */
        double d = P.limite - t;
        *dt = d > 1e-15 ? d : 1e-15;
    }
    pthread_mutex_unlock(&P.m);
    return 0;
}

int ponte_send_data(vecvaluesall *v, int n, int id, void *user) {
    if (!P.ativa) return P.py_dados ? P.py_dados(v, n, id, user) : 0;
    pthread_mutex_lock(&P.m);
    if (!P.mapa_ok) {
        P.i_tempo = -1;
        for (int k = 0; k < P.nsondas; k++) P.indice[k] = -1;
        for (int j = 0; j < v->veccount; j++) {
            const char *nome = v->vecsa[j]->name ? v->vecsa[j]->name : "";
            if (strcasecmp(nome, "time") == 0) P.i_tempo = j;
            for (int k = 0; k < P.nsondas; k++)
                if (strcasecmp(nome, P.nome_sonda[k]) == 0) P.indice[k] = j;
        }
        P.mapa_ok = 1;
    }
    if (P.i_tempo >= 0 && P.i_tempo < v->veccount) {
        double t = v->vecsa[P.i_tempo]->creal;
        P.t = t;
        for (int k = 0; k < P.nsondas; k++) {
            int j = P.indice[k];
            if (j < 0 || j >= v->veccount) continue;
            double x = v->vecsa[j]->creal;
            P.ultimo[k] = x;
            P.tem_ultimo[k] = 1;
            anel *a = &P.amostras[k];
            if (a->cap <= 0) continue;
            int i = (a->ini + a->n) % a->cap;
            a->t[i] = t;
            a->v[i] = x;
            if (a->n < a->cap) a->n++;
            else a->ini = (a->ini + 1) % a->cap; /* cheio: esquece a mais antiga (como o deque) */
        }
    }
    pthread_mutex_unlock(&P.m);
    return 0;
}
