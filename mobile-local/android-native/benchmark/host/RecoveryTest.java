package org.frameshrink.systemcodec;

import java.io.*;
import java.nio.file.Files;
import java.util.*;
import java.util.function.IntConsumer;

public final class RecoveryTest {
    interface Throwing { void run()throws Exception; }
    private static void reject(Throwing body)throws Exception{
        try{body.run();throw new AssertionError("expected failure");}catch(IOException good){}
    }
    private static void check(boolean yes){if(!yes)throw new AssertionError();}
    private static void pending()throws Exception{
        File dir=new File("pending");
        File original=new File("movie.mp4");
        byte[] payload={1,3,7};
        Files.write(original.toPath(),payload);
        reject(()->PendingExport.stage(dir,original,"a.mp4","content://input","","mp4",0,()->true));
        check(original.isFile()&&PendingExport.list(dir).isEmpty());
        String key=PendingExport.hex(PendingExport.sha().digest(payload));
        PendingExport.stage(dir,original,"影片 & camera.mp4","content://input",key,"mp4",0,()->false);
        check(!original.exists());
        PendingExport record=PendingExport.list(dir).get(0);
        check(record.watchKey.equals(key)&&record.bytes==3&&record.sourceUri.equals("content://input"));
        check(record.sourceUris.equals(Collections.singleton("content://input")));
        record.check();
        Files.write(record.media.toPath(),new byte[]{1,3,8});
        reject(record::check);
        check(PendingExport.list(dir).size()==1);
        record.remove();
        File parts=new File("parts");
        check(parts.mkdir());
        for(int i=1;i<=2;i++)Files.write(new File(parts,"part-0000"+i+".mkv").toPath(),payload);
        Set<String> originals=new HashSet<>(Arrays.asList("content://input","content://second","content://third"));
        PendingExport.stage(dir,parts,"camera.mkv","content://input","","mkv",2,()->false,originals);
        record=PendingExport.list(dir).get(0);
        check(record.sourceUris.equals(originals));
        record.check();
        check(record.count==2 && record.bytes==6);
        Files.delete(new File(record.media,"part-00002.mkv").toPath());
        reject(record::check);
        record.remove();
        check(PendingExport.list(dir).isEmpty());
        CheckpointStore jobs=new CheckpointStore(new File("noBackup"));
        File a=jobs.open(payload,"split:30");
        check(a.equals(new CheckpointStore(new File("noBackup")).open(payload,"split:30")));
        check(!a.equals(jobs.open(payload,"split:60")));
        check(!a.equals(jobs.open(new byte[]{1,3,8},"split:30")));
        reject(()->jobs.discard(dir));
        jobs.clear();
        check(!a.exists()&&dir.isDirectory());
        AudioPolicy policy=new AudioPolicy(AudioPolicy.PROPORTIONAL,10000,50000,20000,1000);
        check(policy.retryLimit(12000,20000)==3000);
        check(policy.retryLimit(18000,20000)==1999);
        check(policy.retryLimit(21000,20000)==0);
    }

    private static void metadata()throws Exception{
        HdrGuard guard=new HdrGuard(true);
        byte[] slice={0,0,0,4,2,1,17,17};
        for(int i=0;i<3000;i++)guard.sample(slice,slice.length,4);
        byte[] dynamic={0,0,0,11,78,1,4,6,(byte)181,0,60,0,1,4,(byte)128};
        reject(()->guard.sample(dynamic,dynamic.length,4));
        dynamic[3]=1;
        reject(()->guard.annexB(dynamic,dynamic.length));
        dynamic[8]=38;dynamic[10]=4;
        reject(()->guard.annexB(dynamic,dynamic.length));
        dynamic[4]=124;
        reject(()->guard.annexB(dynamic,dynamic.length));
        byte[] avc={0,0,1,6,4,6,(byte)181,0,60,0,1,4,(byte)128};
        reject(()->new HdrGuard(false).annexB(avc,avc.length));
        byte[] cc={0,0,1,6,4,6,(byte)181,0,49,0,1,4,(byte)128};
        new HdrGuard(false).annexB(cc,cc.length);
        byte[] cll={0,0,1,78,1,(byte)144,4,0,0,3,1,30,(byte)128};
        guard.annexB(cll,cll.length);guard.checkStatic(":max-cll=286,17");
        reject(()->guard.checkStatic(""));
        cll[11]++;
        reject(()->guard.annexB(cll,cll.length));
        reject(()->guard.sample(slice,slice.length-1,4));
    }

    private static final class Driver implements SegmentEncoder.Execute {
        int encodes,muxes;
        public void run(List<String> args,IntConsumer listener)throws IOException{
            boolean join=args.contains("concat");
            if(join)muxes++;else encodes++;
            List<String> command=new ArrayList<>();
            command.add("ffmpeg");command.addAll(args);
            try{
                if(new ProcessBuilder(command).inheritIO().start().waitFor()!=0)throw new IOException("FFmpeg failed");
            }catch(InterruptedException e){throw new IOException(e);}
        }
    }
    private static void resume(String format)throws Exception{
        boolean hevc=format.equals("hevc");
        File source=new File(format+".mp4"),out=new File(format+"-joined.mp4"),work=new File(format);
        check(work.mkdir());
        new Mp4Edit(source).checkVideo(hevc,"",()->false);
        List<String> decode=Arrays.asList("-hide_banner","-nostdin","-v","error","-xerror","-n",
                "-protocol_whitelist","file","-noautorotate","-hwaccel","none","-threads","3","-c:v",format,"-f","mov");
        List<String> options=Arrays.asList("-map","0:v:0","-an","-sn","-dn","-vf","select=not(interlace_type)",
                "-c:v",hevc?"libx265":"libx264","-preset","veryfast","-pix_fmt",hevc?"+yuv420p10le":"+yuv420p",
                "-bf","0","-b:v","42000","-fps_mode","passthrough","-enc_time_base","-1",
                hevc?"-x265-params":"-x264-params",hevc?"bframes=0:open-gop=0:pools=2:frame-threads=2:log-level=error":"bframes=0:open-gop=0:threads=2",
                "-tag:v",hevc?"hvc1":"avc1");
        Driver driver=new Driver();
        SegmentEncoder first=new SegmentEncoder(work,source,out,()->false,n->{},driver);
        reject(()->first.run(decode,options,()->{if(driver.encodes==1)throw new IOException("interrupted");}));
        check(driver.encodes==1&&driver.muxes==0);
        SegmentEncoder resumed=new SegmentEncoder(work,source,out,()->false,n->{},driver);
        resumed.run(decode,options,()->{});
        check(driver.encodes==3&&driver.muxes==1);
        Files.delete(out.toPath());
        File part=new File(work,"segment-00001.mp4");
        try(RandomAccessFile f=new RandomAccessFile(part,"rw")){f.writeByte(17);}
        resumed.run(decode,options,()->{});
        check(driver.encodes==4&&driver.muxes==2);
        new Mp4Edit(out).checkVideo(hevc,"",()->false);
        File hw=new File(format+"-hardware");
        check(hw.mkdir());
        int[] count={0};
        SegmentEncoder.Hardware callback=(start,end,n,total,raw)->{
            count[0]++;
            check(total==3&&n==count[0]&&start>=0&&(end==-1||end>start));
            // The hardware callback contract accepts video-only MP4 packets
            // at a different clock and normalizes them without re-encoding.
            File encoded=new File(work,String.format(Locale.ROOT,"segment-%05d.mp4",n-1));
            driver.run(Arrays.asList("-v","error","-i",encoded.getAbsolutePath(),"-c:v","copy",
                    "-video_track_timescale","1000000",raw.getAbsolutePath()),x->{});
        };
        Files.delete(out.toPath());
        SegmentEncoder hardware=new SegmentEncoder(hw,source,out,()->false,n->{},driver);
        reject(()->hardware.hardware(callback,()->{if(count[0]==1)throw new IOException("cancelled");}));
        check(count[0]==1);
        hardware.hardware(callback,()->{});
        check(count[0]==3);
        new Mp4Edit(out).checkVideo(hevc,"",()->false);
        System.out.println(format+" interrupted and resumed, then recovered exactly one damaged part");
    }
    private static void audio(String value,boolean pitch)throws Exception{
        File source=new File("tempo.mp4");
        File retimed=new File("retimed"+value+".mp4");
        Files.copy(source.toPath(),retimed.toPath());
        Mp4Edit movie=new Mp4Edit(retimed);
        Mp4Edit.Rate rate=Mp4Edit.Rate.parse(value);
        reject(()->movie.prepare(rate,()->false,false));
        check(movie.prepare(rate,()->false,true));
        List<File> outputs=new ArrayList<>();
        List<String> command=new ArrayList<>(Arrays.asList("-hide_banner","-nostdin","-v","error","-xerror","-n",
                "-protocol_whitelist","file","-f","mov","-i",source.getPath()));
        for(int i=0;i<2;i++){
            File out=new File("retime"+value+"-"+i+".m4a");
            outputs.add(out);
            AudioTempo.append(command,out,i,i==0?48000:44100,1,rate,pitch,i==0?4:3.75);
        }
        new Driver().run(command,n->{});
        movie.retime(rate,outputs,()->false);
        Mp4Edit after=new Mp4Edit(retimed);
        check(after.audio.size()==2&&Mp4Edit.frameCount(after.videos.get(0))==480);
    }
    public static void main(String[] args)throws Exception{
        pending();metadata();audio("0.5",false);audio("2",true);resume("h264");resume("hevc");
        System.out.println("Pending export, HDR guard, audio budget and resumable CPU checks passed.");
    }
}
