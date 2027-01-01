package org.frameshrink.systemcodec;

import org.json.JSONArray;
import org.json.JSONObject;
import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;
import java.util.function.IntConsumer;

/** Native software export of ordinary non-fragmented ISO media. Explicit
 * mapping, independent stream checks, and a strict final byte gate. */
final class NativeMovie {
    private static final class Index {
        JSONObject video;
        final List<JSONObject> audio=new ArrayList<>();
        long videoBytes,durationUs,frames,scale;
        int primary;
        long[] sizes;
        byte[] pts;
        String hdr;

        Index(File file,BooleanSupplier stop) throws IOException {
            if(stop.getAsBoolean())throw new IOException("已取消。");
            Mp4Edit index=new Mp4Edit(file);
            if(!index.plainAvForCompression())throw new IOException("此封装含额外轨道或章节，无法安全压缩。");
            Mp4Edit.Box track=index.videos.get(0);
            videoBytes=Mp4Edit.sampleBytes(track);
            frames=Mp4Edit.frameCount(track);
            scale=Mp4Edit.videoClock(track);
            pts=Mp4Edit.presentation(track);
            JSONArray streams=NativeEngine.inspect("-v","error","-protocol_whitelist","file","-f","mov",
                    "-i",file.getPath(),"-show_streams","-of","json").optJSONArray("streams");
            if(streams==null||streams.length()!=index.tracks.size())throw new IOException("无法核实所有视频和音频轨道。");
            boolean chosen=false;
            for(int i=0;i<streams.length();i++){
                JSONObject stream=streams.optJSONObject(i);
                if(stream==null)throw new IOException("无法读取媒体轨道。");
                if("video".equals(stream.optString("codec_type"))&&video==null){
                    video=stream;
                    NativeEngine.requireVideo(video);
                } else if("audio".equals(stream.optString("codec_type"))){
                    JSONObject flags=stream.optJSONObject("disposition");
                    if(!chosen && flags!=null && flags.optInt("default")==1){primary=audio.size();chosen=true;}
                    audio.add(stream);
                } else throw new IOException("仅支持一条视频及多条音轨。");
            }
            if(video==null || index.audio.size()!=audio.size())throw new IOException("封装轨道信息不符。");
            durationUs=Math.round(video.optDouble("duration",0)*1e6);
            if(videoBytes<=0||scale<=0||scale>Integer.MAX_VALUE||durationUs<=0||frames<=0||
                    frames!=video.optLong("nb_frames",frames))
                throw new IOException("视频索引与流信息不匹配。");
            sizes=new long[audio.size()];
            for(int i=0;i<audio.size();i++)sizes[i]=Mp4Edit.sampleBytes(index.audio.get(i));
            hdr=hdrFields(file,video);
            index.checkVideo("hevc".equals(video.optString("codec_name")),hdr,stop);
        }
    }
    private static int number(JSONObject object,String key,int scale)throws IOException{
        String[] pair=object.optString(key).split("/");
        try{
            double n=Long.parseLong(pair[0])*(double)scale/(pair.length==1?1:Long.parseLong(pair[1]));
            if(!Double.isFinite(n)||n<0||n>Integer.MAX_VALUE)throw new NumberFormatException();
            return (int)Math.round(n);
        }catch(NumberFormatException e){throw new IOException("HDR 静态元数据无效。");}
    }
    private static String pair(JSONObject obj,String name)throws IOException{
        return "("+number(obj,name+"_x",50000)+","+number(obj,name+"_y",50000)+")";
    }
    private static String hdrFields(File file,JSONObject video)throws IOException{
        JSONObject decoded=NativeEngine.inspect("-v","error","-protocol_whitelist","file","-f","mov",
                "-select_streams","v:0","-read_intervals","%+#12","-i",file.getPath(),
                "-show_frames","-show_entries","frame=side_data_list:frame_side_data","-of","json");
        JSONArray frames=decoded.optJSONArray("frames");
        if(frames==null||frames.length()==0)throw new IOException("无法验证视频首帧，请检查文件。");
        String master="",light="";
        for(int i=-1;i<frames.length();i++){
            JSONObject object=i<0?video:frames.optJSONObject(i);
            JSONArray entries=object==null?null:object.optJSONArray("side_data_list");
            if(entries==null)continue;
            for(int j=0;j<entries.length();j++){
                JSONObject side=entries.optJSONObject(j);
                if(side==null)continue;
                String type=side.optString("side_data_type");
                if(type.contains("Dolby Vision")||type.contains("DOVI")||type.contains("HDR10+")||
                        type.contains("2094")||type.contains("HDR Vivid"))
                    throw new IOException("不支持压缩含动态 HDR 元数据的视频。");
                if(type.contains("Mastering display")){
                    master=":master-display=G"+pair(side,"green")+"B"+pair(side,"blue")+"R"+pair(side,"red")+
                            "WP"+pair(side,"white_point")+"L("+number(side,"max_luminance",10000)+","+
                            number(side,"min_luminance",10000)+")";
                }
                if(type.contains("Content light level")){
                    light=":max-cll="+number(side,"max_content",1)+","+number(side,"max_average",1);
                }
            }
        }
        return master+light;
    }

    final File input,output;
    final NativeEngine engine;
    final BooleanSupplier stop;
    final Index original;
    final String label,audioCodec;
    final AudioPolicy policy;
    final boolean mov;
    final long cap;
    final boolean[] drop;
    final int[] rates;
    final byte[][] fingerprints;
    final long overhead;
    int bitrate,changed,kept;
    volatile int attempt;
    long frames(){return original.frames;}
    long firstBytes,reserved;

    NativeMovie(File input,File output,NativeEngine engine,BooleanSupplier stop,
                long cap,int requested,int encoder) throws IOException {
        this.input=input;this.output=output;this.engine=engine;this.stop=stop;this.cap=cap;
        mov=output.getName().endsWith(".mov");
        NativeEngine.load();
        original=new Index(input,stop);
        label="hevc".equals(original.video.optString("codec_name"))?"libx265":"libx264";
        audioCodec=NativeAudio.codec(encoder);
        long audioBytes=0;
        for(long size:original.sizes)audioBytes=Math.addExact(audioBytes,size);
        if(audioBytes>input.length()-original.videoBytes)throw new IOException("无法验证音视频样本总大小。");
        overhead=Math.max(4096,input.length()-audioBytes-original.videoBytes);
        policy=new AudioPolicy(requested,audioBytes,input.length(),cap,overhead);
        rates=new int[original.sizes.length];
        drop=new boolean[rates.length];
        fingerprints=new byte[rates.length][];
        plan(policy.budget);
    }
    private void plan(long budget)throws IOException{
        changed=kept=0; reserved=overhead;
        Mp4Edit index=null;
        for(int i=0;i<rates.length;i++){
            if(stop.getAsBoolean())throw new IOException("已取消。");
            drop[i]=policy.mode==AudioPolicy.EMERGENCY && i!=original.primary;
            if(drop[i])continue;
            kept++;
            long allowance=policy.mode==AudioPolicy.PROPORTIONAL?
                    AudioPolicy.share(budget,original.sizes[i],policy.original):budget;
            if(original.sizes[i]<=allowance){
                if(fingerprints[i]==null){
                    if(index==null)index=new Mp4Edit(input);
                    fingerprints[i]=index.audioFingerprint(index.audio.get(i),stop);
                }
                rates[i]=0;reserved+=original.sizes[i];continue;
            }
            JSONObject a=original.audio.get(i);
            long us=Math.round(a.optDouble("duration",original.durationUs/1e6)*1e6);
            if(audioCodec.equals("flac")||audioCodec.equals("alac")){
                if(mov&&audioCodec.equals("flac"))throw new IOException("MOV 无法输出 FLAC，请选择 ALAC。");
                int bitDepth=Math.max(a.optInt("bits_per_sample"),a.optInt("bits_per_raw_sample"));
                if(bitDepth>24 || a.optString("codec_name").startsWith("pcm_f"))
                    throw new IOException("当前无损编码无法保留该音频位深，请选择原样复制。");
                rates[i]=-1;reserved+=allowance;
            } else {
                rates[i]=NativeAudio.bitrate(audioCodec,allowance,us,a.optInt("sample_rate"),a.optInt("channels"));
                reserved+=Math.min(allowance,Math.round(rates[i]*us/8e6*1.035)+2048);
            }
            changed++;
        }
        bitrate=NativeEngine.bitrate(cap-reserved,original.durationUs);
    }

    private List<String> arguments(File encoded){
        List<String> args=new ArrayList<>(Arrays.asList("-hide_banner","-nostdin","-v","error","-xerror","-n",
                "-protocol_whitelist","file","-noautorotate","-hwaccel","none","-threads","3",
                "-c:v",original.video.optString("codec_name"),"-f","mov","-i",input.getPath()));
        if(encoded==null) {
            args.addAll(Arrays.asList("-map","0"));
            for(int i=0;i<rates.length;i++)if(drop[i])args.addAll(Arrays.asList("-map","-0:a:"+i));
        } else {
            args.addAll(Arrays.asList("-protocol_whitelist","file","-f","mov","-i",encoded.getPath()));
            // Source audio only, never a second lossy generation.
            for(int i=0,a=0;i<=rates.length;i++){
                if(i==original.video.optInt("index"))args.addAll(Arrays.asList("-map","1:v:0"));
                else {if(!drop[a])args.addAll(Arrays.asList("-map","0:a:"+a));a++;}
            }
        }
        args.addAll(Arrays.asList("-map_metadata","0","-map_chapters","0","-c","copy"));
        if(encoded==null)NativeEngine.videoOptions(args,original.video,original.durationUs,bitrate,original.hdr);
        String tag=original.video.optString("codec_tag_string");
        if(tag.equals("hvc1")||tag.equals("hev1")||tag.equals("avc1"))args.addAll(Arrays.asList("-tag:v",tag));
        for(int i=0,j=0;i<rates.length;i++){
            if(drop[i])continue;
            if(rates[i]!=0) {
                args.addAll(Arrays.asList("-c:a:"+j,audioCodec));
                if(rates[i]>0)args.addAll(Arrays.asList("-b:a:"+j,Integer.toString(rates[i])));
            }
            j++;
        }
        args.addAll(Arrays.asList("-video_track_timescale",Long.toString(original.scale),"-f",mov?"mov":"mp4",output.getPath()));
        return args;
    }
    private static void sameTime(JSONObject before,JSONObject after,double tolerance)throws IOException{
        for(String key:new String[]{"start_time","duration"}){
            double initial=before.optDouble(key,0),actual=after.optDouble(key,0);
            if(!Double.isFinite(initial)||!Double.isFinite(actual)||Math.abs(initial-actual)>tolerance)
                throw new IOException("成品轨道的起点或时长不符。"+before.optString("codec_name")+" "+key+
                        " "+initial+" → "+actual);
        }
    }
    private static String display(JSONObject item){
        JSONArray entries=item.optJSONArray("side_data_list");
        if(entries!=null)for(int i=0;i<entries.length();i++){
            JSONObject entry=entries.optJSONObject(i);
            if(entry!=null && entry.has("displaymatrix"))return entry.optString("displaymatrix");
        }
        return "";
    }
    private long verify(Index result)throws IOException{
        NativeEngine.verifyVideo(original.video,result.video);
        sameTime(original.video,result.video,.05);
        if(original.scale!=result.scale||original.frames!=result.frames||!Arrays.equals(original.pts,result.pts)||
                !original.hdr.equals(result.hdr)||!display(original.video).equals(display(result.video))||
                !original.video.optString("sample_aspect_ratio").equals(result.video.optString("sample_aspect_ratio")))
            throw new IOException("成品改变了视频时间轴、HDR 或显示规格。");
        if(result.audio.size()!=kept)throw new IOException("成品音轨数量不符。");
        long audioBytes=0;
        Mp4Edit index=null;
        for(int i=0,j=0;i<rates.length;i++){
            if(drop[i])continue;
            JSONObject before=original.audio.get(i),after=result.audio.get(j);
            String codec=rates[i]==0?before.optString("codec_name"):audioCodec;
            NativeAudio.verify(before,after,codec);
            sameTime(before,after,rates[i]==0?.002:.05);
            if(rates[i]==0){
                if(index==null)index=new Mp4Edit(output);
                if(!Arrays.equals(fingerprints[i],index.audioFingerprint(index.audio.get(j),stop)))
                    throw new IOException("第 "+(i+1)+" 条原音轨的样本或时间轴发生变化。");
            }
            audioBytes+=result.sizes[j++];
        }
        return audioBytes;
    }
    String run(Consumer<String> report, IntConsumer progress)throws IOException{
        File encoded=null;
        try{
            for(attempt=1;attempt<=3;attempt++){
                if(stop.getAsBoolean())throw new IOException("已取消。");
                Files.deleteIfExists(output.toPath());
                final int pass=attempt;
                report.accept(encoded==null?"FFmpeg · "+label+" · 第 "+attempt+" 轮 · "+bitrate/1000+" kb/s":
                        "视频已符合预算 · 仅重新编码原音轨");
                long start=android.os.SystemClock.elapsedRealtime();
                android.util.Log.i("FrameShrinkExport","encoding attempt="+attempt+" bitrate="+bitrate);
                boolean audioOnly=encoded!=null;
                engine.execute(input.getParentFile(),arguments(encoded).toArray(new String[0]),stop,
                        frames->{if(pass==attempt&&!audioOnly)progress.accept(frames);});
                long size=output.length();
                if(size<=0)throw new IOException("未产生有效文件。");
                if(attempt==1)firstBytes=size;
                android.util.Log.i("FrameShrinkExport","round_result attempt="+attempt+" bytes="+size+" bitrate="+bitrate+
                        " elapsed_ms="+(android.os.SystemClock.elapsedRealtime()-start)+" encoder="+label);
                report.accept("正在核对视频时间轴、色彩和音轨…");
                Index result=new Index(output,stop);
                long actual=verify(result);
                long limit=policy.finalLimit(Math.min(size,cap-1));
                if(actual>limit) {
                    if(rates.length==0||audioCodec.equals("alac")||audioCodec.equals("flac"))
                        throw new IOException("原音轨无损转码超过预算，请提高上限或改用有损编码。");
                    long narrower=policy.retryLimit(size-actual,cap);
                    if(narrower>0 && size<cap && attempt<3){
                        int videoRate=bitrate;
                        plan((long)(narrower*.94));
                        bitrate=videoRate;
                        if(encoded==null){
                            encoded=File.createTempFile("retry-video-",".mp4",output.getParentFile());
                            Files.move(output.toPath(),encoded.toPath(),java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                        }
                    }else{
                        if(encoded!=null){Files.deleteIfExists(encoded.toPath());encoded=null;}
                        plan((long)(limit*.94));
                    }
                } else if(size>=cap){
                    if(encoded!=null){Files.deleteIfExists(encoded.toPath());encoded=null;}
                    long room=cap-1-(size-result.videoBytes);
                    bitrate=(int)(bitrate*Math.min(.98,.98*room/Math.max(1,result.videoBytes)));
                    if(bitrate<8000)throw new IOException("保留音轨后视频可用空间不足。");
                } else {
                    policy.verify(size,actual);
                    return "编码器 FFmpeg · "+label+"（CPU 软解软编）\n保留 "+kept+" / "+rates.length+
                            " 轨 · "+(changed==0?"音频原样复制":changed+" 轨转 "+audioCodec);
                }
            }
            throw new IOException("三次测量仍超出体积或音频预算，请提高上限。");
        }finally{
            if(encoded!=null)encoded.delete();
        }
    }
}
