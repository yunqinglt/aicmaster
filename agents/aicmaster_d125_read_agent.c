/* D125 returnable SRAM service. No erase, program, WREN or eFuse operation.
 * Entry 0x30043100, mailbox 0x30043d00, payload 0x30043e00.
 * Runs on the BROM stack, returns to its USB handler. No IRQ/CPU setup.
 */
#include <stdint.h>
#define R(a) (*(volatile uint32_t *)(uintptr_t)(a))
struct mailbox { uint32_t magic, op, address, length, sequence, done; int32_t result;
 uint32_t jedec, regs[32]; };
#define BOX ((volatile struct mailbox *)0x30043d00)
#define DATA ((volatile uint8_t *)0x30043e00)
static int transfer(const uint8_t *tx, uint32_t nt, volatile uint8_t *rx, uint32_t nr)
{
 uint32_t sent=0,got=0,limit=4000000;
 R(0x10400010)=0;R(0x10400014)=0xffffffff;
 R(0x10400018)=0x80008000;
 R(0x10400030)=nt+nr;R(0x10400034)=nt;R(0x10400038)=nt;
 R(0x10400008)=0x80000184;
 while(sent<nt||got<nr){
  uint32_t fs=R(0x1040001c);
  if(sent<nt&&((fs>>16)&0xff)<64) *(volatile uint8_t *)0x10400200=tx[sent++];
  if(got<nr&&(fs&0xff))rx[got++]=*(volatile uint8_t *)0x10400300;
  if(R(0x10400014)&0xf00)return -3;
  if(!--limit)return -4;
 }
 while(!(R(0x10400014)&0x1000))if(!--limit)return -5;
 return 0;
}
__attribute__((section(".text.entry"))) int service(void)
{
 volatile struct mailbox *m=BOX;
 if(m->magic!=0x44313235) return -1;
 m->done=0;m->result=-2;
 if(m->op==0){
  m->regs[0]=R(0x18020460);m->regs[1]=R(0x10400004);
  m->regs[2]=R(0x10400008);m->regs[3]=R(0x10400024);
  for(unsigned i=0;i<6;i++)m->regs[4+i]=R(0x10700180+4*i);
  m->regs[10]=R(0x18000000);m->regs[11]=R(0x18020464);
  m->regs[12]=0;m->regs[13]=0;
  m->regs[14]=0;m->regs[15]=R(0x10400040);m->regs[16]=R(0x10400050);m->regs[17]=R(0x10400038);m->regs[18]=R(0x10400000);m->regs[19]=R(0x10400014);m->regs[20]=R(0x1040001c);
  m->result=0;
 } else if(m->op==1||m->op==2){
  uint32_t clock=R(0x18020460),pll=R(0x18020020),pins[6],saved[11];
  static const uint32_t offsets[11]={4,8,12,16,24,32,36,48,52,56,64};
  uint8_t cmd[5]={0x9f},id[3]={0};int result;
  if(m->length>1024||m->address>=0x1000000||m->length>0x1000000-m->address)goto done;
  R(0x18020020)=(pll|0x40000)&~0x100000;
  R(0x18020460)=(clock|0x01630000)&~0x1000;
  for(unsigned i=0;i<11;i++)saved[i]=R(0x10400000+offsets[i]);
  for(unsigned i=0;i<6;i++)pins[i]=R(0x10700180+4*i);
  /* Preserve the board WP/HOLD setup. Four-wire SPI0 uses AF2. */
  R(0x10700184)=0x322;R(0x10700188)=0x322;
  R(0x10700190)=0x22;R(0x10700194)=0x22;
  R(0x10400004)=0x80000083;
  for(unsigned wait=0;wait<10000 && (R(0x10400004)&0x80000000);wait++);
  R(0x10400004)=0x83;R(0x10400008)=0x184;R(0x10400024)=0x1002;
  result=transfer(cmd,1,id,3);
  m->jedec=id[0]|((uint32_t)id[1]<<8)|((uint32_t)id[2]<<16);
  if(!result && (id[0]==0||id[0]==255))result=-6;
  if(!result){
   if(m->op==1){cmd[0]=0x5a;cmd[1]=0;cmd[2]=0;cmd[3]=0;cmd[4]=0xff;
    result=transfer(cmd,5,DATA,256);
   }else{
    cmd[0]=3;cmd[1]=m->address>>16;cmd[2]=m->address>>8;cmd[3]=m->address;
    result=transfer(cmd,4,DATA,m->length);
   }
  }
  R(0x10400008)=0x184;
  R(0x10400018)=0x80008000;R(0x10400014)=0xffffffff;
  for(unsigned i=0;i<11;i++)R(0x10400000+offsets[i])=saved[i]&0x7fffffff;
  for(unsigned i=0;i<6;i++)R(0x10700180+4*i)=pins[i];
  R(0x18020460)=clock;R(0x18020020)=pll;m->result=result;
 }
done:
 m->done=m->sequence^0x454e4f44;
 __asm__ volatile("fence rw,rw" ::: "memory");
 return 0;
}
