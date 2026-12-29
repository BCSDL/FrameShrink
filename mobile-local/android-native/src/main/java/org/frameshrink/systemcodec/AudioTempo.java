package org.frameshrink.systemcodec;

import java.io.File;
import java.io.IOException;
import java.util.Arrays;
import java.util.List;

/** Each audio stream keeps its own sample clock. Mp4Edit restores its display offset. */
final class AudioTempo {
    static void append(List<String> args,File output,int index,int hz,int channels,
                       Mp4Edit.Rate speed,boolean pitch)throws IOException{
        double factor=speed.value();
        if(hz<8000||hz>96000||channels<1||channels>8||factor<.1||factor>8)
            throw new IOException("AAC 变速需要 8–96 kHz、1–8 声道和 0.1–8 倍。");
        StringBuilder filter=new StringBuilder("asetpts=PTS-STARTPTS");
        if(pitch){
            long shifted=Math.round(hz*factor);
            if(Math.abs(shifted-hz*factor)>.00001)
                throw new IOException("变调倍速无法由该轨的采样率精确表示，请改用保留音高。");
            filter.append(",asetrate=").append(shifted).append(",aresample=").append(hz);
        }else{
            // Keep atempo stages in its overlap-add range, including large speedups.
            while(factor>2){filter.append(",atempo=2");factor/=2;}
            while(factor<.5){filter.append(",atempo=0.5");factor*=2;}
            filter.append(",atempo=").append(factor);
        }
        int bitrate=channels*Math.min(160000,hz*5);
        args.addAll(Arrays.asList("-map","0:a:"+index,"-map_chapters","-1","-map_metadata","-1",
                "-af",filter.toString(),"-c:a","aac","-b:a",Integer.toString(bitrate),
                "-movie_timescale",Integer.toString(hz),"-f","mp4",output.getAbsolutePath()));
    }
}