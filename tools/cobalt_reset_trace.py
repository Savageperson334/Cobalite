#!/usr/bin/env python3
"""Bounded, deliberately partial Thumb startup interpreter for stock Cobalt images.
No MIDI, no device access, no peripheral simulation except optional SCB VTOR/CPACR.
Unsupported instructions or memory accesses stop execution rather than guess.
Requires cobalt_fetch_probe.py in the same directory for validated SysEx decoding.
"""
import argparse, struct, pathlib, json
from collections import deque, Counter
from cobalt_fetch_probe import decode
MASK=0xffffffff
BASE=0x410000
class Stop(Exception): pass
class CPU:
    def __init__(self, report, image, scb=False):
        self.image=image; self.lo=0x20000000 if report['role']=='panel' else 0x20400000
        self.ram=bytearray([0xa5])*(0x20000 if report['role']=='panel' else 0x60000)
        self.r=[0]*16; self.r[13]=int(report['sp'],16); self.r[14]=0xffffffff; self.r[15]=int(report['reset'],16)&~1
        self.z=False; self.c=False; self.n=False; self.v=False; self.primask=0
        self.scb={0xe000ed08:0,0xe000ed88:0} if scb else {}; self.io=[]; self.trace=deque(maxlen=12); self.stats=Counter(); self.count=0
        self.pc=self.r[15]; self.it=[]
    def read(self,a,n):
        if BASE<=a<=BASE+len(self.image)-n: return int.from_bytes(self.image[a-BASE:a-BASE+n],'little')
        if self.lo<=a<=self.lo+len(self.ram)-n: return int.from_bytes(self.ram[a-self.lo:a-self.lo+n],'little')
        if a in self.scb and n==4:
            self.io.append({'op':'read','address':hex(a),'value':hex(self.scb[a])}); return self.scb[a]
        raise Stop(f'unmodeled read at {a:#010x} ({n} bytes)')
    def write(self,a,n,v):
        v&=(1<<(n*8))-1
        if self.lo<=a<=self.lo+len(self.ram)-n:
            self.ram[a-self.lo:a-self.lo+n]=v.to_bytes(n,'little'); self.stats['sram_bytes_written']+=n; return
        if a in self.scb and n==4:
            self.scb[a]=v; self.io.append({'op':'write','address':hex(a),'value':hex(v)}); return
        raise Stop(f'unmodeled write at {a:#010x} ({n} bytes, value {v:#x})')
    def flags(self,v): self.z=(v&MASK)==0; self.n=bool(v&0x80000000)
    def sub(self,a,b):
        v=(a-b)&MASK; self.flags(v); self.c=a>=b; self.v=bool(((a^b)&(a^v))&0x80000000); return v
    def add(self,a,b):
        v=(a+b)&MASK; self.flags(v); self.c=a+b>MASK; self.v=bool((~(a^b)&(a^v))&0x80000000); return v
    def branch(self,target):
        if not target&1: raise Stop(f'non-Thumb branch target {target:#x}')
        self.r[15]=target&~1
    def step(self):
        a=self.r[15]; self.pc=a; h=self.read(a,2); r=self.r; r[15]=a+2; self.trace.append(hex(a)); self.count+=1
        # Only the IT NE / ITE HI / ITE LS forms observed in these images.
        if self.it:
            take=self.it.pop(0)
            if h&0xf800==0x2000:
                if take:r[(h>>8)&7]=h&255
            elif h&0xf800==0x4800:
                if take:r[(h>>8)&7]=self.read(((a+4)&~3)+(h&255)*4,4)
            elif h==0xf04f and self.read(a+2,2)==0x2204:
                r[15]=a+4
                if take:r[2]=0x04000400
            else:raise Stop(f'unsupported IT instruction {h:04x}')
            return
        if h==0xbf18:self.it=[not self.z];return
        if h==0xbf8c:self.it=[self.c and not self.z,not self.c or self.z];return
        if h==0xbf94:self.it=[not self.c or self.z,self.c and not self.z];return
        # Thumb-1 encodings
        if h&0xfe00==0xb400:
            regs=[i for i in range(8) if h>>i&1]+([14] if h&0x100 else []); r[13]-=4*len(regs)
            for j,i in enumerate(regs): self.write(r[13]+j*4,4,r[i])
        elif h&0xfe00==0xbc00:
            regs=[i for i in range(8) if h>>i&1]+([15] if h&0x100 else [])
            for i in regs:
                v=self.read(r[13],4);r[13]+=4
                if i==15:self.branch(v)
                else:r[i]=v
        elif h&0xff00==0x4600:r[(h&7)|((h>>4)&8)]=r[(h>>3)&15]
        elif h&0xff87==0x4700:self.branch(r[(h>>3)&15])
        elif h&0xf800==0x1000:
            shift=((h>>6)&31) or 32;v=r[(h>>3)&7];self.c=bool((v>>(shift-1))&1);r[h&7]=((v if v<0x80000000 else v-0x100000000)>>shift)&MASK;self.flags(r[h&7])
        elif h&0xf800==0x4800: r[(h>>8)&7]=self.read(((a+4)&~3)+(h&255)*4,4)
        elif h&0xffc0==0x4280: self.sub(r[h&7],r[(h>>3)&7])
        elif h&0xff80==0xb080: r[13]-=(h&127)*4
        elif h&0xff80==0xb000: r[13]+=(h&127)*4
        elif h&0xf000==0xd000 and (h>>8)&15<14:
            cond=(h>>8)&15; tests=[self.z,not self.z,self.c,not self.c,self.n,not self.n,self.v,not self.v,self.c and not self.z,not self.c or self.z,self.n==self.v,self.n!=self.v,not self.z and self.n==self.v,self.z or self.n!=self.v]
            if tests[cond]: r[15]=a+4+struct.unpack('b',bytes([h&255]))[0]*2
        elif h&0xf800==0xe000:
            imm=h&0x7ff; r[15]=a+4+2*(imm-2048 if imm&1024 else imm)
        elif h&0xffc0==0x43c0: i=h&7; r[i]=~r[(h>>3)&7]&MASK; self.flags(r[i])
        elif h&0xff00==0x4400: i=(h&7)|((h>>4)&8); r[i]=(r[i]+r[(h>>3)&15])&MASK
        elif h&0xf800==0x2800:self.sub(r[(h>>8)&7],h&255)
        elif h&0xf800==0x3000: i=(h>>8)&7; r[i]=self.add(r[i],h&255)
        elif h&0xf800==0x3800: i=(h>>8)&7; r[i]=self.sub(r[i],h&255)
        elif h&0xfe00==0x1a00: r[h&7]=self.sub(r[(h>>3)&7],r[(h>>6)&7])
        elif h&0xf800==0x2000: r[(h>>8)&7]=h&255; self.flags(h&255)
        elif h&0xf800==0x6000: self.write((r[(h>>3)&7]+((h>>6)&31)*4)&MASK,4,r[h&7])
        elif h&0xf800==0x6800: r[h&7]=self.read((r[(h>>3)&7]+((h>>6)&31)*4)&MASK,4)
        elif h&0xf800==0x7000: self.write((r[(h>>3)&7]+((h>>6)&31))&MASK,1,r[h&7])
        elif h&0xf800==0x9000: self.write(r[13]+(h&255)*4,4,r[(h>>8)&7])
        elif h&0xf800==0x9800: r[(h>>8)&7]=self.read(r[13]+(h&255)*4,4)
        elif h&0xf800==0x0800:
            shift=((h>>6)&31) or 32; v=r[(h>>3)&7]; self.c=bool((v>>(shift-1))&1); r[h&7]=v>>shift; self.flags(r[h&7])
        elif h&0xf500==0xb100:
            zero=r[h&7]==0; nonzero=bool(h&0x800); imm=((h>>3)&31)*2+((h>>9)&1)*64
            if zero!=nonzero:r[15]=a+4+imm
        elif h==0xb672: self.primask=1
        elif h==0xb662: self.primask=0
        elif h&0xff87==0x4780: target=r[(h>>3)&15]; r[14]=(a+2)|1; self.branch(target)
        elif h==0xbf00: pass
        else:
            q=self.read(a+2,2); r[15]=a+4
            if h==0xe92d:
                regs=[i for i in range(15) if q>>i&1];r[13]-=4*len(regs)
                for j,i in enumerate(regs):self.write(r[13]+j*4,4,r[i])
            elif h&0xf800==0xf000 and q&0xd000==0xd000:
                sign=(h>>10)&1;j1=(q>>13)&1;j2=(q>>11)&1;i1=1^(j1^sign);i2=1^(j2^sign);imm=(sign<<24)|(i1<<23)|(i2<<22)|((h&1023)<<12)|((q&2047)<<1);imm-= (1<<25) if sign else 0;r[14]=(a+4)|1;r[15]=a+4+imm
            elif h&0xfff0 in (0xf850,0xf840) and q&0x0f00==0x0b00:
                rn=h&15; rt=q>>12; inc=q&255; addr=r[rn]
                if h&0xfff0==0xf850:r[rt]=self.read(addr,4)
                else:self.write(addr,4,r[rt])
                r[rn]=(addr+inc)&MASK
            elif h&0xfff0==0xf020 and q&0xf0ff in (0x0003,0x007f): r[(q>>8)&15]=r[h&15]&~(q&255)&MASK
            elif h==0xf3ef and q&0xf0ff==0x8010:r[(q>>8)&15]=self.primask
            elif h&0xfff0==0xfab0 and q&0xf0f0==0xf080 and (h&15)==(q&15):r[(q>>8)&15]=32-r[h&15].bit_length()
            elif h==0xf3bf and q in (0x8f5f,0x8f4f,0x8f6f):pass # single-threaded memory barriers
            elif h==0xf443 and q==0x0370:r[3]|=0xf00000
            else:raise Stop(f'unsupported instruction {h:04x} {q:04x} at {a:#010x}')
    def run(self,limit):
        reason='instruction limit'
        try:
            for _ in range(limit):self.step()
        except Stop as e:reason=str(e)
        return {'instructions_attempted':self.count,'instructions_completed':self.count-(reason!='instruction limit'),'stop_pc':hex(self.pc),'reason':reason,'sram_bytes_written':self.stats['sram_bytes_written'],'core_register_io':self.io,'last_pcs':list(self.trace)}

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('files',nargs='+');ap.add_argument('--scb',action='store_true');ap.add_argument('--limit',type=int,default=1000000);args=ap.parse_args()
    for f in args.files:
        raw=pathlib.Path(f).read_bytes();report,image=decode(raw)
        if not report['vectors_plausible'] or report['container_bytes']!=len(raw):raise ValueError('invalid complete image')
        cpu=CPU(report,image,args.scb); result=cpu.run(max(1,min(args.limit,2000000))); print(json.dumps({'role':report['role'],'image_sha256':report['image_sha256'],**result},indent=2))
if __name__=='__main__':main()
