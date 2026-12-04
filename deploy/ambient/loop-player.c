/* Standalone offline WAV loop transport. Does not select or stop other sources.
 * The source coordinator must grant exclusive output before invoking this tool.
 */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/prctl.h>
#include <time.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

/* Alarm transport reuses the supervisor with its existing 16 kHz tone and
 * one second of silence. Ambient builds retain their original PCM contract. */
#ifndef MIPOD_WAV_RATE
#define MIPOD_WAV_RATE 24000
#endif
#ifndef MIPOD_LOOP_SILENCE_SAMPLES
#define MIPOD_LOOP_SILENCE_SAMPLES 0
#endif
#ifndef MIPOD_CHILD_DEATH_SIGNAL
#define MIPOD_CHILD_DEATH_SIGNAL SIGTERM
#endif
#define STRING_VALUE_(value) #value
#define STRING_VALUE(value) STRING_VALUE_(value)

static volatile sig_atomic_t stopping;
static volatile sig_atomic_t player_pid;
static void stop(int signal_number) {
    (void)signal_number;
    stopping = 1;
    if (player_pid > 0) kill((pid_t)player_pid, SIGTERM);
}
static uint32_t le32(const unsigned char *p) {
    return (uint32_t)p[0] | (uint32_t)p[1]<<8 | (uint32_t)p[2]<<16 | (uint32_t)p[3]<<24;
}
static unsigned le16(const unsigned char *p) { return p[0] | (unsigned)p[1]<<8; }

int main(int argc, char **argv) {
    pid_t original_parent = getppid();
    unsigned char header[44];
    struct stat info;
    int source = -1, transport[2], result = 1, status;
    unsigned char *samples = NULL;
    pid_t child;
    if (argc != 2) { fprintf(stderr, "usage: loop-player ASSET.wav\n"); return 2; }
    source = open(argv[1], O_RDONLY | O_NOFOLLOW);
    if (source < 0 || fstat(source, &info) || !S_ISREG(info.st_mode) ||
        info.st_size < 46 || info.st_size > 1024*1024 || read(source, header, 44) != 44) goto invalid;
    if (memcmp(header,"RIFF",4) || memcmp(header+8,"WAVEfmt ",8) ||
        le32(header+16)!=16 || le16(header+20)!=1 || le16(header+22)!=1 ||
        le32(header+24)!=MIPOD_WAV_RATE || le32(header+28)!=MIPOD_WAV_RATE*2 || le16(header+32)!=2 ||
        le16(header+34)!=16 || memcmp(header+36,"data",4) ||
        le32(header+4)!=(uint32_t)info.st_size-8 ||
        le32(header+40)!=(uint32_t)info.st_size-44 || le32(header+40)%2) goto invalid;
    size_t length = le32(header+40), position = 0;
    size_t cycle_length = length + (size_t)MIPOD_LOOP_SILENCE_SAMPLES*2;
    if (cycle_length > 2*1024*1024 || cycle_length < length) goto invalid;
    samples = calloc(1, cycle_length);
    if (!samples) goto cleanup;
    while (position < length) {
        ssize_t count = read(source, samples+position, length-position);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) goto cleanup;
        position += (size_t)count;
    }
    close(source); source = -1;
    struct sigaction action = {0};
    action.sa_handler = stop;
    sigemptyset(&action.sa_mask);
    sigaction(SIGTERM, &action, NULL); sigaction(SIGINT, &action, NULL);
    signal(SIGPIPE, SIG_IGN);
    if (prctl(PR_SET_PDEATHSIG,SIGTERM) || getppid()!=original_parent) goto cleanup;
    if (pipe(transport)) goto cleanup;
    /* Block termination across fork/publication so no child escapes shutdown. */
    sigset_t blocked, previous;
    sigemptyset(&blocked); sigaddset(&blocked,SIGTERM); sigaddset(&blocked,SIGINT);
    sigprocmask(SIG_BLOCK,&blocked,&previous);
    pid_t supervisor = getpid();
    child = fork();
    if (child == 0) {
        signal(SIGTERM,SIG_DFL); signal(SIGINT,SIG_DFL); signal(SIGPIPE,SIG_DFL);
        if (prctl(PR_SET_PDEATHSIG,MIPOD_CHILD_DEATH_SIGNAL) || getppid()!=supervisor) _exit(126);
        sigprocmask(SIG_SETMASK,&previous,NULL);
        close(transport[1]);
        if (dup2(transport[0],STDIN_FILENO) < 0) _exit(126);
        close(transport[0]);
        execlp("aplay","aplay","-q","-D","default","-t","raw","-f","S16_LE",
               "-r",STRING_VALUE(MIPOD_WAV_RATE),"-c","1",(char *)NULL);
        _exit(127);
    }
    if (child > 0) player_pid = child;
    sigprocmask(SIG_SETMASK,&previous,NULL);
    close(transport[0]);
    if (child < 0) { close(transport[1]); goto cleanup; }
    position = 0;
    while (!stopping) {
        ssize_t count = write(transport[1],samples+position,cycle_length-position);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) break;
        position = (position+(size_t)count)%cycle_length;
    }
    close(transport[1]);
    if (stopping) kill(child,SIGTERM);
    /* Bound shutdown even when an output process ignores SIGTERM. */
    struct timespec pause = {0, 10000000};
    unsigned waits = 0;
    for (;;) {
        pid_t waited = waitpid(child,&status,WNOHANG);
        if (waited == child) break;
        if (waited < 0 && errno != EINTR) goto cleanup;
        if (++waits == 100) kill(child,SIGKILL);
        nanosleep(&pause,NULL);
    }
    player_pid = 0;
    result = stopping ? 0 : (WIFEXITED(status) && WEXITSTATUS(status)==0 ? 0 : 1);
    goto cleanup;
invalid:
    fprintf(stderr,"unsupported or invalid local WAV asset\n");
cleanup:
    if(source>=0) close(source);
    free(samples);
    return result;
}
