package org.frameshrink.systemcodec;

import java.io.IOException;
import java.util.Arrays;

/**
 * Inspect compressed packets, not decoded frames. A late dynamic metadata
 * event must not slip past the startup probe. Both MP4 length-prefixed NALs
 * and MediaExtractor's Annex B output feed the same SEI parser.
 */
final class HdrGuard {
    private final boolean hevc;
    private byte[] rbsp=new byte[256];
    private byte[] master,light;
    HdrGuard(boolean hevc){this.hevc=hevc;}

    private static void valid(boolean ok)throws IOException{
        if(!ok)throw new IOException("视频 NAL 或 SEI 数据无效，无法核验 HDR。");
    }
    private static void unsupported()throws IOException{
        throw new IOException("检测到动态 HDR 或增强层，无法安全重编码，请保留原视频。");
    }
    private static int number(byte[] b,int pos,int n)throws IOException{
        valid(pos>=0&&n>0&&n<=4&&pos<=b.length-n);
        int value=0;
        for(int i=0;i<n;i++)value=(value<<8)|(b[pos+i]&255);
        return value;
    }

    // Full-box flags, entry count, 8-byte box header and 78-byte visual header.
    int configuration(byte[] stsd)throws IOException{
        int length=number(stsd,8,4);
        valid(length>=86 && length==stsd.length-8 && number(stsd,4,4)==1);
        int width=0;
        for(int p=94;p<stsd.length;){
            int size=number(stsd,p,4),kind=number(stsd,p+4,4);
            valid(size>=8&&size<=stsd.length-p);
            if(kind==0x64766343||kind==0x64767643||kind==0x64767743)unsupported(); // dvcC, dvvC, dvwC
            if(kind==(hevc?0x68766343:0x61766343)){
                valid(width==0 && size>=(hevc?31:13));
                width=(stsd[p+8+(hevc?21:4)]&3)+1;
                if(hevc){
                    int arrays=stsd[p+30]&255,q=p+31;
                    while(arrays-->0){
                        valid(q<=p+size-3);
                        int count=number(stsd,q+1,2);q+=3;
                        while(count-->0){
                            int n=number(stsd,q,2);q+=2;
                            valid(n<=p+size-q);nal(stsd,q,q+n);q+=n;
                        }
                    }
                    valid(q==p+size);
                }
            }
            p+=size;
        }
        valid(width>0);
        return width;
    }

    void sample(byte[] data,int size,int width)throws IOException{
        valid(size>0&&size<=data.length);
        for(int p=0;p<size;){
            valid(p<=size-width);
            int bytes=number(data,p,width);p+=width;
            valid(bytes>0&&bytes<=size-p);
            nal(data,p,p+bytes);p+=bytes;
        }
    }
    private static int start(byte[] data,int p,int size){
        for(int i=p+2;i<size;){
            if(data[i]==0){i++;continue;}
            if(data[i]==1&&data[i-1]==0&&data[i-2]==0)return i-2;
            i+=3;
        }
        return size;
    }
    void annexB(byte[] data,int size)throws IOException{
        valid(size>0&&size<=data.length);
        int p=start(data,0,size);
        if(p>1){sample(data,size,4);return;}
        while(p<size){
            p+=3;
            int end=start(data,p,size);
            nal(data,p,end);p=end;
        }
    }
    private void nal(byte[] data,int p,int end)throws IOException{
        valid(end-p>=(hevc?2:1));
        int kind=hevc?(data[p]&126)>>1:data[p]&31;
        if(hevc&&(kind==62||kind==63))unsupported();
        if(hevc?kind!=39&&kind!=40:kind!=6)return;
        p+=hevc?2:1;
        valid(end-p<=4*1024*1024);
        if(rbsp.length<end-p)rbsp=new byte[end-p];
        int n=0,zeros=0;
        for(;p<end;p++){
            byte x=data[p];
            if(zeros==2&&x==3){zeros=0;continue;}
            rbsp[n++]=x;
            zeros=x==0?zeros+1:0;
        }
        while(n>0&&rbsp[n-1]==0)n--;
        valid(n>0&&(rbsp[n-1]&255)==128);n--;
        int i=0;
        while(i<n){
            int type=0,len=0;
            do{valid(i<n);type+=rbsp[i]&255;}while(rbsp[i++]==-1);
            do{valid(i<n);len+=rbsp[i]&255;}while(rbsp[i++]==-1);
            valid(len<=n-i);
            if(type==4&&len>=3){
                int provider=number(rbsp,i,3);
                // ITU-T T.35: SMPTE ST 2094-40, CUVA HDR Vivid.
                if(provider==0xb5003c||provider==0x260004)unsupported();
            }
            if(type==137||type==144){
                valid(len==(type==137?24:4));
                byte[] value=Arrays.copyOfRange(rbsp,i,i+len);
                byte[] previous=type==137?master:light;
                if(previous!=null&&!Arrays.equals(previous,value))unsupported();
                if(type==137)master=value;else light=value;
            }
            i+=len;
        }
    }
    byte[] staticMetadata(){
        if(master==null && light==null)return null;
        byte[] values=new byte[29];
        if(master!=null){values[0]|=1;System.arraycopy(master,0,values,1,24);}
        if(light!=null){values[0]|=2;System.arraycopy(light,0,values,25,4);}
        return values;
    }
    void checkStatic(String fields)throws IOException{
        if(master!=null&&!fields.contains("master-display=")||light!=null&&!fields.contains("max-cll="))
            throw new IOException("发现未能从首帧确认的 HDR 静态元数据。");
    }
}