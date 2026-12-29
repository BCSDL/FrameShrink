package org.frameshrink.systemcodec;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.*;
import java.util.function.BooleanSupplier;
import java.util.function.IntConsumer;

/**
 * Video-only MKV bridge input has normalized zero-based PTS and a 90 kHz
 * clock. Seek on the source timeline and use frame counts rather than
 * rounding cut times to a guessed FPS. Never concatenate different SPS/PPS.
 */
final class SegmentEncoder {
    interface Execute { void run(List<String> args,IntConsumer progress)throws IOException; }
    interface Gate { void waitUntilReady()throws IOException; }
    interface Hardware {
        void encode(long fromUs,long toUs,int ordinal,int total,File temp)throws IOException;
    }
    private static final long CLOCK=90000, SPAN=60*CLOCK;
    private static final class Cut {
        final long pts;
        final int frame;
        Cut(long pts,int frame){this.pts=pts;this.frame=frame;}
        long us(){return (pts*1000000L+CLOCK/2)/CLOCK;}
    }
    private final List<Cut> cuts=new ArrayList<>();
    private final File work,input,target;
    private final byte[] expected;
    private int frames;
    private final BooleanSupplier stop;
    private final IntConsumer progress;
    private final Execute execute;

    SegmentEncoder(File work,File source,File target,BooleanSupplier stop,IntConsumer progress,Execute execute)throws IOException{
        this.work=work;this.input=source;this.target=target;
        this.stop=stop;this.progress=progress;this.execute=execute;
        Mp4Edit video=new Mp4Edit(source);
        Mp4Edit.Box track=video.videos.get(0);
        if(video.tracks.size()!=1 || Mp4Edit.videoClock(track)!=CLOCK || Mp4Edit.frameCount(track)>2000000)
            throw new IOException("只有标准 MKV 视频中间轨可分段续作。");
        expected=Mp4Edit.presentation(track,pts->{
            if(cuts.isEmpty()||pts-cuts.get(cuts.size()-1).pts>=SPAN)cuts.add(new Cut(pts,frames));
            frames++;
        });
        if(cuts.size()>10000)throw new IOException("断点数量过多。");
    }
    private void running()throws IOException{
        if(stop.getAsBoolean())throw new IOException("已取消。");
    }
    private byte[] digest(File part)throws IOException{
        try(InputStream in=new FileInputStream(part)){return PendingExport.digest(in,stop);}
    }
    private boolean valid(File part,File receipt)throws IOException{
        return part.isFile()&&part.length()>0&&receipt.isFile()&&receipt.length()==32&&
                Arrays.equals(Files.readAllBytes(receipt.toPath()),digest(part));
    }
    private void checkPart(Mp4Edit video,int count)throws IOException{
        Mp4Edit.Box track=video.videos.get(0);
        if(video.tracks.size()!=1||Mp4Edit.frameCount(track)!=count||Mp4Edit.videoClock(track)!=CLOCK)
            throw new IOException("续作分段的帧数或时基不符，请关闭断点续作。");
    }

    void run(List<String> decode,List<String> encode,Gate gate)throws IOException{
        run(decode,encode,gate,null);
    }

    void hardware(Hardware codec,Gate gate)throws IOException{
        run(Collections.emptyList(),Collections.emptyList(),gate,Objects.requireNonNull(codec));
    }

    private void run(List<String> decode,List<String> encode,Gate gate,Hardware hw)throws IOException{
        StringBuilder plan=new StringBuilder("ffconcat version 1.0\n");
        byte[] config=null;
        for(int i=0;i<cuts.size();i++){
            running();
            Cut cut=cuts.get(i),next=i+1<cuts.size()?cuts.get(i+1):null;
            int end=next==null?frames:next.frame;
            String name=String.format(Locale.ROOT,"segment-%05d.mp4",i);
            File part=new File(work,name),receipt=new File(work,name+".sha256");
            if(!valid(part,receipt)){
                gate.waitUntilReady();
                running();
                Files.deleteIfExists(receipt.toPath());
                Files.deleteIfExists(part.toPath());
                File temp=new File(work,"active.mp4");
                Files.deleteIfExists(temp.toPath());
                try{
                    if(hw==null){
                        List<String> args=new ArrayList<>(decode);
                        if(cut.pts>0)args.addAll(Arrays.asList("-ss",cut.us()+"us"));
                        args.addAll(Arrays.asList("-i",input.getAbsolutePath()));
                        args.addAll(encode);
                        args.addAll(Arrays.asList("-frames:v",Integer.toString(end-cut.frame),"-video_track_timescale",
                                Long.toString(CLOCK),"-f","mp4",temp.getAbsolutePath()));
                        execute.run(args,n->progress.accept(Math.min(end,cut.frame+n)));
                    }else{
                        // Media3 may choose another track timescale. Remux the
                        // compressed packets before auditing the exact timeline.
                        File raw=new File(work,"mediacodec.mp4");
                        Files.deleteIfExists(raw.toPath());
                        try{
                            hw.encode(cut.us(),next==null?-1:next.us(),i+1,cuts.size(),raw);
                            running();
                            execute.run(Arrays.asList("-hide_banner","-nostdin","-v","error","-xerror","-n",
                                    "-protocol_whitelist","file","-f","mov","-i",raw.getAbsolutePath(),
                                    "-map","0:v:0","-c:v","copy","-video_track_timescale",Long.toString(CLOCK),
                                    "-f","mp4",temp.getAbsolutePath()),n->{});
                        }finally{raw.delete();}
                    }
                    running();
                    checkPart(new Mp4Edit(temp),end-cut.frame);
                    byte[] hash=digest(temp);
                    Files.move(temp.toPath(),part.toPath(),StandardCopyOption.ATOMIC_MOVE);
                    try(FileOutputStream out=new FileOutputStream(receipt)){
                        out.write(hash);out.getFD().sync();
                    }
                }finally{temp.delete();}
            }
            Mp4Edit video=new Mp4Edit(part);
            checkPart(video,end-cut.frame);
            byte[] current=video.codecConfig();
            if(config!=null&&!Arrays.equals(config,current))
                throw new IOException("各分段编码配置不同，请关闭断点续作。");
            config=current;
            plan.append("file ").append(name).append('\n');
            if(next!=null)plan.append("duration ").append(next.us()-cut.us()).append("us\n");
            progress.accept(end);
        }
        running();
        File list=new File(work,"concat.txt");
        Files.write(list.toPath(),plan.toString().getBytes(StandardCharsets.US_ASCII));
        execute.run(Arrays.asList("-hide_banner","-nostdin","-v","error","-xerror","-n",
                "-protocol_whitelist","file","-f","concat","-safe","1","-auto_convert","0",
                "-i",list.getAbsolutePath(),"-map","0:v:0","-c:v","copy",
                "-video_track_timescale",Long.toString(CLOCK),"-f","mp4",target.getAbsolutePath()),n->{});
        Mp4Edit merged=new Mp4Edit(target);
        checkPart(merged,frames);
        if(!Arrays.equals(config,merged.codecConfig())||
                !Arrays.equals(expected,Mp4Edit.presentation(merged.videos.get(0))))
            throw new IOException("分段合并后时间轴或编码配置发生变化，请关闭断点续作。");
    }
}