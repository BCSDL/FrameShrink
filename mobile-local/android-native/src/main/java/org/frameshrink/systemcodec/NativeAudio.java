package org.frameshrink.systemcodec;

import org.json.JSONException;
import org.json.JSONObject;
import java.io.BufferedReader;
import java.io.File;
import java.io.FileReader;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.function.BooleanSupplier;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/** Software audio is opt-in. The bitrate ladder never downmixes or resamples. */
final class NativeAudio {
    private static final int[] AC3={640,576,512,448,384,320,256,224,192,160,128,112,96,80,64,56,48,40,32};
    private static final int[] AAC_RATES={96000,88200,64000,48000,44100,32000,24000,22050,16000,12000,11025,8000};
    private static final String[] NAMES={"aac","aac","ac3","eac3","alac","flac"};
    static String codec(int selection) throws IOException {
        if (selection<0 || selection>=NAMES.length) throw new IOException("无效的音频编码器。");
        return NAMES[selection];
    }

    static int bitrate(String codec,long bytes,long durationUs,int rate,int channels) throws IOException {
        boolean aac=codec.equals("aac");
        boolean supported=false;
        if (aac) {
            for(int hz:AAC_RATES) if(hz==rate) supported=true;
        } else supported=rate==48000 || rate==44100 || rate==32000;
        if (!supported || channels<1 || (channels>6 && !(aac && channels==8)) || durationUs<=0)
            throw new IOException(codec+" 不支持保留 "+rate+" Hz / "+channels+" 声道，请改为原样复制。");
        double max=.96*bytes*8000000d/(durationUs+3072e6/rate);
        if (aac) max=Math.min(max,Math.min(6L*rate*channels,(channels>2?96000L:160000L)*channels));
        for(int k:aac?AudioPolicy.LADDER:AC3)
            if (k>=(aac?16:32)*channels && k*1000<=max) return k*1000;
        throw new IOException("音频预算过小，无法保留原采样率和声道数。");
    }

    static JSONObject track(File source,String format,int index) throws IOException {
        try {
            return NativeEngine.inspect("-v","error","-protocol_whitelist","file","-f",format,"-i",source.getPath(),
                    "-select_streams","a:"+index,"-show_entries",
                    "stream=codec_name,channels,sample_rate,channel_layout,duration","-of","json")
                    .getJSONArray("streams").getJSONObject(0);
        } catch(JSONException e){ throw new IOException("无法取得音频轨道信息。",e); }
    }
    static void verify(JSONObject source,JSONObject result,String codec) throws IOException {
        String layout=source.optString("channel_layout","");
        if (!codec.equals(result.optString("codec_name")) ||
                source.optInt("sample_rate")!=result.optInt("sample_rate") ||
                source.optInt("channels")!=result.optInt("channels") ||
                (!layout.isEmpty() && !layout.equals("unknown") && !layout.equals(result.optString("channel_layout"))))
            throw new IOException("音轨编码、采样率或声道布局与预期不符。");
    }

    static void retime(NativeEngine engine,File source,int count,Mp4Edit.Rate speed,boolean pitch,
                       List<File> outputs,BooleanSupplier stop)throws IOException{
        NativeEngine.load();
        List<String> args=new ArrayList<>(Arrays.asList("-hide_banner","-nostdin","-v","error","-xerror","-n",
                "-protocol_whitelist","file","-f","mov","-i",source.getPath()));
        List<JSONObject> streams=new ArrayList<>();
        for(int i=0;i<count;i++){
            if(stop.getAsBoolean())throw new IOException("已取消。");
            JSONObject stream=track(source,"mov",i);
            streams.add(stream);
            if(!"aac".equals(stream.optString("codec_name")))throw new IOException("此变速路径需要 AAC 音轨。");
            File out=File.createTempFile("retime-",".m4a",source.getParentFile());
            outputs.add(out);Files.delete(out.toPath());
            AudioTempo.append(args,out,i,stream.optInt("sample_rate"),stream.optInt("channels"),speed,pitch,
                    stream.optDouble("duration",0));
        }
        engine.execute(source.getParentFile(),args.toArray(new String[0]),stop,n->{});
        for(int i=0;i<count;i++)verify(streams.get(i),track(outputs.get(i),"mov",0),"aac");
    }

    // Second output uses the same decoder. Count actual unpadded samples and
    // validate the source PTS against their running sum, without staging
    // gigabytes of uncompressed PCM or retaining a JSON object per frame.
    private static long samples(File audit,int channels,int rate,BooleanSupplier stop) throws IOException {
        long total=0;
        boolean validClock=false;
        try(BufferedReader r=new BufferedReader(new FileReader(audit))) {
            String line;
            while((line=r.readLine())!=null) {
                if (stop.getAsBoolean()) throw new IOException("已取消。");
                if(line.startsWith("#tb ")) validClock=line.endsWith(" 1/"+rate);
                if(line.startsWith("#")) continue;
                String[] row=line.split(",",6);
                if(!validClock || row.length<5)throw new IOException("无法核对解码音频时基。");
                long pts=Long.parseLong(row[2].trim()),n=Long.parseLong(row[3].trim());
                long bytes=Long.parseLong(row[4].trim());
                if (n<=0 || n>Integer.MAX_VALUE || bytes!=4L*n*channels || Math.abs(pts-total)>rate/500+1)
                    throw new IOException("音频含有间隙或样本数不匹配，请选择原样复制。");
                total=Math.addExact(total,n);
            }
        }
        if(total<=0)throw new IOException("没有可验证的音频样本。");
        return total;
    }

    static long replace(NativeEngine engine,File source,File folder,int i,String codec,
                        int rate,int channels,long allowance,long estimateUs,BooleanSupplier stop) throws IOException {
        if(codec.equals("flac") || codec.equals("alac"))
            throw new IOException("MKV 暂支持转为 AAC、AC-3 或 E-AC-3，亦可保留原始无损音轨。");
        NativeEngine.load();
        JSONObject input=track(source,"matroska",i);
        if (input.optInt("channels")!=channels || input.optInt("sample_rate")!=rate)
            throw new IOException("原音轨采样率或声道数与容器不一致。");
        File m4a=new File(folder,i+".m4a"), audit=new File(folder,i+".crc");
        String stream="0:a:"+i;
        long budget=allowance;
        boolean pad=false;
        for(int round=0;round<5;round++) {
            if(stop.getAsBoolean())throw new IOException("已取消。");
            Files.deleteIfExists(m4a.toPath());
            Files.deleteIfExists(audit.toPath());
            int target=bitrate(codec,budget,estimateUs,rate,channels);
            String[] args={"-hide_banner","-nostdin","-v","error","-xerror","-n",
                    "-protocol_whitelist","file","-f","matroska","-i",source.getPath(),
                    "-map",stream,"-map_chapters","-1","-map_metadata","-1",
                    "-af",pad?"asetpts=N/SR/TB,apad=pad_len=256":"asetpts=N/SR/TB",
                    "-c:a",codec,"-b:a",Integer.toString(target),"-movie_timescale",Integer.toString(rate),
                    "-f","mp4",m4a.getPath(),
                    "-map",stream,"-af","asetpts=PTS-STARTPTS","-c:a","pcm_f32le",
                    "-f","framecrc",audit.getPath()};
            engine.execute(folder,args,stop,ignored->{});
            long count=samples(audit,channels,rate,stop);
            Files.delete(audit.toPath());
            verify(input,track(m4a,"mov",0),codec);
            long[] data=Mp4Edit.encodedAudio(m4a,rate);
            long payload=data[0], packets=data[1], skip=data[2], frame=codec.equals("aac")?1024:1536;
            long tail=packets*frame-count-skip;
            if(frame==1536 && !pad && skip==256 && tail<0 && tail>=-256) {pad=true;continue;}
            if(tail<0||tail>=frame)throw new IOException("音频编码延迟或填充不匹配，请改用原样复制。");
            if(payload<=allowance) {
                Files.write(new File(folder,i+".samples").toPath(),Long.toString(count).getBytes(StandardCharsets.US_ASCII));
                Files.write(new File(folder,i+".skip").toPath(),Long.toString(skip).getBytes(StandardCharsets.US_ASCII));
                return payload;
            }
            estimateUs=Math.round(count*1e6/rate);
            budget=(long)(budget*.96*allowance/payload);
        }
        throw new IOException("音频转码后仍超过分配预算，请提高上限。");
    }
}
