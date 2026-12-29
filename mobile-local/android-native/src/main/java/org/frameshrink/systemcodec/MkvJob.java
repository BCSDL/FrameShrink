package org.frameshrink.systemcodec;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileReader;
import java.io.IOException;
import java.nio.file.Files;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;

/** Owns a newly created cache subdirectory for one Matroska export. The final
 * output is always outside this directory and is published only after checks. */
final class MkvJob {
    private static native void process(String src,String dir,int index,String encoded,String out) throws IOException;
    final File folder,video,encoded;
    File source;
    private android.os.ParcelFileDescriptor descriptor;
    private android.system.StructStat initial;
    private static boolean same(android.system.StructStat a,android.system.StructStat b){
        return a.st_dev==b.st_dev&&a.st_ino==b.st_ino&&a.st_size==b.st_size&&
                a.st_mtim.tv_sec==b.st_mtim.tv_sec&&a.st_mtim.tv_nsec==b.st_mtim.tv_nsec&&
                a.st_ctim.tv_sec==b.st_ctim.tv_sec&&a.st_ctim.tv_nsec==b.st_ctim.tv_nsec;
    }

    // For an ordinary seekable SAF file the bridge can open its pinned read
    // descriptor directly. Pipes, range-backed assets, transient descriptors
    // and providers without a reopenable file use the private copy instead.
    boolean readDirect(android.content.ContentResolver resolver,android.net.Uri uri,long cap,long reported){
        if(reported<cap)return false;
        android.content.res.AssetFileDescriptor asset=null;
        try{
            asset=resolver.openAssetFileDescriptor(uri,"r");
            if(asset==null||asset.getStartOffset()!=0||asset.getLength()!=reported)return false;
            android.os.ParcelFileDescriptor p=asset.getParcelFileDescriptor();
            android.system.StructStat stat=android.system.Os.fstat(p.getFileDescriptor());
            if(!android.system.OsConstants.S_ISREG(stat.st_mode)||stat.st_size!=reported)return false;
            android.os.ParcelFileDescriptor owned=android.os.ParcelFileDescriptor.dup(p.getFileDescriptor());
            try{
                File candidate=new File("/proc/self/fd/"+owned.getFd());
                try(java.io.RandomAccessFile reader=new java.io.RandomAccessFile(candidate,"r")){
                    if(!same(stat,android.system.Os.fstat(reader.getFD()))||reader.length()!=reported)return false;
                    reader.seek(reported-1);
                    if(reader.read()<0)return false;
                }
                descriptor=owned;source=candidate;initial=stat;
                return true;
            }finally{if(descriptor==null)owned.close();}
        }catch(Exception unsupported){return false;}
        finally{if(asset!=null)try{asset.close();}catch(IOException ignored){}}
    }
    private void unchanged()throws IOException{
        if(descriptor==null)return;
        try{
            if(!same(initial,android.system.Os.fstat(descriptor.getFileDescriptor())))
                throw new IOException("原片在处理期间发生变化，已停止交付。");
        }catch(android.system.ErrnoException e){throw new IOException("原片已无法读取。",e);}
    }
    private final BooleanSupplier stopped;
    private final boolean cpu;
    private Track[] tracks;
    private NativeEngine engine;
    private String codec;
    private long videoDurationUs;
    private int primary;
    private AudioPolicy policy;
    private long overhead,audio;
    private int changed,kept;
    private static final class Track {
        int rate,channels;
        long bytes;
        boolean float32;
    }

    MkvJob(File cache, boolean cpu, BooleanSupplier stopped) throws IOException {
        try { System.loadLibrary("frameshrink_mkv"); }
        catch(LinkageError e) {throw new IOException("此设备无法载入 MKV 封装模块。",e);}
        this.stopped=stopped;
        this.cpu=cpu;
        folder=Files.createTempDirectory(cache.toPath(),"fs-mkv-").toFile();
        source=new File(folder,"source.mkv");
        video=new File(folder,"video.mp4");
        encoded=new File(folder,"encoded.mp4");
    }
    private void check() throws IOException { if(stopped.getAsBoolean())throw new IOException("已取消。"); }
    void close() {
        if(descriptor!=null)try{descriptor.close();}catch(IOException ignored){}finally{descriptor=null;}
        File[] temps=folder.listFiles();
        if(temps!=null)for(File f:temps)f.delete();
        folder.delete();
    }
    private static long[] numbers(BufferedReader r,int n) throws IOException {
        String line=r.readLine();
        if(line==null)throw new IOException("读取轨道信息失败。");
        String[] items=line.trim().split("\\s+");
        if(items.length!=n)throw new IOException("轨道索引不完整。");
        long[] result=new long[n];
        for(int i=0;i<n;i++) {
            result[i]=Long.parseLong(items[i]);
            if(result[i]<0)throw new IOException("轨道数据无效。");
        }
        return result;
    }
    void extract() throws IOException {
        check();
        process(source.getPath(),folder.getPath(),-1,null,null);
        check();unchanged();
    }
    void prepare(int requested,long cap,NativeEngine engine,int encoder,long durationUs,Consumer<String> report) throws IOException {
        this.engine=engine;
        this.codec=NativeAudio.codec(encoder);
        videoDurationUs=durationUs;
        try(BufferedReader r=new BufferedReader(new FileReader(new File(folder,"info.txt")))) {
            long[] info=numbers(r,4);
            if(info[0]==0||info[1]==0||info[1]>source.length()||info[2]>source.length()-info[1]||info[3]>256)
                throw new IOException("无法核对 MKV 轨道体积。");
            tracks=new Track[(int)info[3]];
            long sum=0;
            primary=-1;
            for(int i=0;i<tracks.length;i++) {
                long[] fields=numbers(r,6);
                if(fields[0]!=i||fields[1]<=0)throw new IOException("缺少完整音频包。");
                Track a=tracks[i]=new Track();
                a.bytes=fields[1]; sum=Math.addExact(sum,a.bytes);
                a.rate=Math.toIntExact(fields[2]);a.channels=Math.toIntExact(fields[3]);
                if(fields[4]!=0&&primary<0)primary=i;
                a.float32=fields[5]!=0;
            }
            if(primary<0)primary=0;
            if(sum!=info[2])throw new IOException("音频数据量不符。");
            overhead=Math.max(4096,source.length()-info[1]-sum);
            policy=new AudioPolicy(requested,sum,source.length(),cap,overhead);
        }
        prepareAudio(policy.budget, report);
    }
    private void prepareAudio(long target,Consumer<String> report) throws IOException {
        audio=changed=kept=0;
        for(int i=0;i<tracks.length;i++) {
            check();
            Track a=tracks[i];
            if(policy.mode==AudioPolicy.EMERGENCY&&i!=primary) {
                if(!new File(folder,i+".drop").createNewFile())throw new IOException("无法设置保留音轨。");
                continue;
            }
            kept++;
            long allowance=policy.mode==AudioPolicy.PROPORTIONAL?
                    AudioPolicy.share(target,a.bytes,policy.original):target;
            if(a.bytes<=allowance) {audio+=a.bytes;continue;}
            if(engine!=null) {
                report.accept("FFmpeg · 音轨 "+(i+1)+" / "+tracks.length+" → "+codec);
                long us=a.float32?(long)(a.bytes*250000d/a.channels/a.rate):videoDurationUs;
                audio+=NativeAudio.replace(engine,source,folder,i,codec,a.rate,a.channels,allowance,us,stopped);
                changed++;
                continue;
            }
            if(!a.float32||a.channels<1||a.channels>6||a.rate<8000||a.rate>96000)
                throw new IOException("系统模式只可将 1–6 声道浮点 PCM 转为 AAC。请改用 CPU 软解软编或保留音轨。");
            DeviceCodecs.aacEncoder(a.rate,a.channels,cpu);
            report.accept("音轨 "+(i+1)+" / "+tracks.length+" · 32 位浮点 PCM → AAC");
            File pcm=new File(folder,i+".pcm");
            File m4a=new File(folder,i+".m4a");
            Files.deleteIfExists(m4a.toPath());
            process(source.getPath(),folder.getPath(),i,null,null);
            if(pcm.length()!=a.bytes)throw new IOException("音频样本不完整。");
            long duration=(long)(pcm.length()*250000d/a.channels/a.rate);
            int bitrate=AudioPolicy.bitrate(allowance,duration,a.rate,a.channels);
            long actual=0;
            for(int round=0;round<3;round++) {
                check();
                Files.deleteIfExists(m4a.toPath());
                actual=PcmEncoder.encode(pcm,m4a,a.rate,a.channels,bitrate,cpu,stopped);
                if(actual<=allowance)break;
                bitrate=AudioPolicy.bitrate(AudioPolicy.share(allowance,allowance,actual),duration,a.rate,a.channels);
            }
            Files.delete(pcm.toPath());
            if(actual>allowance)throw new IOException("AAC 实测超过分配预算。");
            changed++;
            audio+=actual;
        }
    }
    long reserved() { return overhead+audio; }
    String summary() {
        return "MKV · 保留 "+kept+" / "+tracks.length+" 轨 · "+(changed>0?changed+" 轨转 "+codec.toUpperCase(java.util.Locale.ROOT):"音频原样复制");
    }
    void remux(File output,Consumer<String> report) throws IOException {
        unchanged();
        report.accept("正在封装，核对 MKV 时间轴…");
        for(int attempt=0;attempt<3;attempt++) {
            check();
            Files.deleteIfExists(output.toPath());
            process(source.getPath(),folder.getPath(),-1,encoded.getPath(),output.getPath());
            check();
            long allowed=policy.finalLimit(output.length());
            if(audio<=allowed)break;
            if(attempt==2||policy.mode!=AudioPolicy.PROPORTIONAL)break;
            prepareAudio((long)(policy.retryLimit(output.length()-audio,Long.MAX_VALUE)*.94),report);
        }
        unchanged();
        policy.verify(output.length(),audio);
    }
}
