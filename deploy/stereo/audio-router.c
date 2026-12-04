#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

/* Fixed wire format: one source byte (S/B), then 44100 Hz S16_LE stereo.
 * The most recently started source takes priority. No microphone is opened. */
static long long now_ms(void) {
 struct timespec t; clock_gettime(CLOCK_MONOTONIC,&t);
 return (long long)t.tv_sec*1000+t.tv_nsec/1000000;
}
static int send_all(int fd,const void *data,size_t n) {
 const char *p=data;
 while(n) { ssize_t k=send(fd,p,n,MSG_NOSIGNAL); if(k<0&&errno==EINTR)continue; if(k<=0)return -1; p+=k;n-=k; }
 return 0;
}
static int address(struct sockaddr_in *a,const char *ip) {
 memset(a,0,sizeof(*a));a->sin_family=AF_INET;a->sin_port=htons(1706);
 return inet_pton(AF_INET,ip,&a->sin_addr)==1?0:-1;
}
static int sender(char source,const char *ip) {
 if(source!='S'&&source!='B')return 2;
 struct sockaddr_in a; if(address(&a,ip))return 2;
 int sock=-1; unsigned char buf[8196]; size_t used=0;
 long long deadline=0;
 for(;;) {
  ssize_t n=read(STDIN_FILENO,buf+used,source=='B'?1764:8192);
  if(n<0&&errno==EINTR)continue;
  if(n<=0)break;
  size_t total=used+(size_t)n, aligned=total&~(size_t)3;
  used=total-aligned;
  unsigned char tail[4]; memcpy(tail,buf+aligned,used);
  if(!aligned) {memcpy(buf,tail,used);continue;}
  if(source=='B') {
   struct timespec t;clock_gettime(CLOCK_MONOTONIC,&t);
   long long now=(long long)t.tv_sec*1000000000+t.tv_nsec;
   if(!deadline||now-deadline>200000000)deadline=now;
   if(deadline>now){struct timespec wake={deadline/1000000000,deadline%1000000000};while(clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&wake,NULL)==EINTR){}}
   deadline+=(long long)aligned*1000000000/176400;
  }
  if(sock<0) {
   sock=socket(AF_INET,SOCK_STREAM,0);
   struct timeval tv={2,0}; setsockopt(sock,SOL_SOCKET,SO_SNDTIMEO,&tv,sizeof(tv));
   int yes=1, limit=32768;setsockopt(sock,IPPROTO_TCP,TCP_NODELAY,&yes,sizeof(yes));
   setsockopt(sock,SOL_SOCKET,SO_SNDBUF,&limit,sizeof(limit));
   if(connect(sock,(void*)&a,sizeof(a))||send_all(sock,&source,1)) {close(sock);sock=-1;memcpy(buf,tail,used);continue;}
  }
  if(send_all(sock,buf,aligned)) {close(sock);sock=-1;}
  memcpy(buf,tail,used);
 }
 if(sock>=0)close(sock);
 return 0;
}
struct client { int fd; char source; unsigned char tail[4]; size_t used; long long accepted, last_audio; };
static void mark(const char *path,char source) {
 FILE *f=fopen(path,"w"); if(f){fprintf(f,"%c\n",source);fclose(f);}
}
static int server(const char *ip,const char *fifo,const char *state) {
 struct sockaddr_in a;if(address(&a,ip))return 2;
 int listener=socket(AF_INET,SOCK_STREAM,0),yes=1;
 setsockopt(listener,SOL_SOCKET,SO_REUSEADDR,&yes,sizeof(yes));
 int limit=32768;setsockopt(listener,SOL_SOCKET,SO_RCVBUF,&limit,sizeof(limit));
 if(bind(listener,(void*)&a,sizeof(a))||listen(listener,8)){perror("listen");return 1;}
 fcntl(listener,F_SETFL,O_NONBLOCK);
 int out=open(fifo,O_RDWR|O_NONBLOCK);if(out<0){perror("fifo");return 1;}
 struct client clients[8]; memset(clients,0,sizeof(clients));
 for(int i=0;i<8;i++)clients[i].fd=-1;
 int active=-1; char selected='-';
 for(;;) {
  struct pollfd p[9];p[0]=(struct pollfd){listener,POLLIN,0};
  for(int i=0;i<8;i++)p[i+1]=(struct pollfd){clients[i].fd,POLLIN,0};
  int r=poll(p,9,100);if(r<0){if(errno==EINTR)continue;return 1;}
  if(p[0].revents&POLLIN){
   int fd=accept(listener,NULL,NULL),slot=-1;
   for(int i=0;i<8;i++)if(clients[i].fd<0){slot=i;break;}
   if(fd>=0){if(slot<0)close(fd);else{fcntl(fd,F_SETFL,O_NONBLOCK);clients[slot]=(struct client){.fd=fd,.accepted=now_ms()};}}
  }
  /* A newly active source wins; continuing audio cannot take it back. */
  for(int pass=0;pass<2;pass++)for(int i=0;i<8;i++) {
   struct client *c=&clients[i]; if(c->fd<0)continue;
   if(!c->source&&now_ms()-c->accepted>2000){close(c->fd);c->fd=-1;continue;}
   if(!p[i+1].revents)continue;
   if(!c->source){
    char s;ssize_t n=recv(c->fd,&s,1,0);
    if(n<=0|| (s!='S'&&s!='B')){close(c->fd);c->fd=-1;continue;}
    c->source=s;
   }
   if((pass==0)!=(c->source=='B'))continue;
   unsigned char buf[8196];memcpy(buf,c->tail,c->used);
   ssize_t n=recv(c->fd,buf+c->used,8192,0);
   if(n<0&&(errno==EAGAIN||errno==EINTR))continue;
   if(n<=0){close(c->fd);c->fd=-1;continue;}
   size_t size=(size_t)n+c->used,aligned=size&~(size_t)3;
   c->used=size-aligned;memcpy(c->tail,buf+aligned,c->used);
   long long now=now_ms();
   if(aligned==0)continue;
   if(active<0||now-c->last_audio>500)active=i;
   c->last_audio=now;
   if(active!=i)continue;
   if(selected!=c->source){selected=c->source;mark(state,selected);}
   size_t pos=0;
   while(pos<aligned){
    ssize_t k=write(out,buf+pos,aligned-pos);
    if(k>0){pos+=(size_t)k;continue;}
    if(k<0&&errno==EINTR)continue;
    if(k<0&&errno==EAGAIN){struct pollfd w={out,POLLOUT,0};if(poll(&w,1,100)>0)continue;}
    break;
   }
  }
 }
}
int main(int argc,char **argv){
 signal(SIGPIPE,SIG_IGN);
 if(argc==5&&!strcmp(argv[1],"serve"))return server(argv[2],argv[3],argv[4]);
 if(argc==4&&!strcmp(argv[1],"send")&&strlen(argv[2])==1)return sender(argv[2][0],argv[3]);
 return 2;
}
