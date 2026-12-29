package org.frameshrink.systemcodec;

import java.io.IOException;
import java.math.BigInteger;

/** Size planning uses audio sample bytes, excluding container framing and video. */
final class AudioPolicy {
    static final int COPY=0, AUTO=1, EMERGENCY=2, PROPORTIONAL=3;
    static final String[] LABELS={"所有音轨原样复制（默认）","自动判断（可能删轨）","单轨应急 · 仅留默认轨","保持原音频体积占比"};
    static final int[] LADDER={896,768,640,576,512,448,384,352,320,288,256,240,224,208,192,176,160,144,128,
            120,112,104,96,88,80,72,64,60,56,52,48,44,40,36,32,28,24,20,16};
    final int mode;
    final long input, original, budget;
    final long available;

    AudioPolicy(int requested,long bytes,long total,long cap,long overhead) throws IOException {
        if(requested<COPY||requested>PROPORTIONAL||bytes<0||bytes>total||total<=0)
            throw new IOException("音频策略或输入大小无效。");
        input=total;
        original=bytes;
        available=cap-overhead;
        if(available<=4096)throw new IOException("上限不足以容纳封装开销。");
        mode=bytes==0?COPY:requested==AUTO?(bytes<=available*.35?COPY:bytes>=available*.60?EMERGENCY:PROPORTIONAL):requested;
        budget=mode==EMERGENCY?share(available,15,100):mode==PROPORTIONAL?share(available,bytes,total):bytes;
        if(mode==COPY&&bytes>=available)throw new IOException("上限无法容纳全部原音轨，请提高上限或明确选择其他音频策略。");
    }
    static long share(long whole,long numerator,long denominator) {
        BigInteger result=BigInteger.valueOf(whole).multiply(BigInteger.valueOf(numerator))
                .divide(BigInteger.valueOf(denominator));
        if(result.bitLength()>63)throw new ArithmeticException("音频分配超出范围。");
        return result.longValue();
    }
    static int bitrate(long bytes,long durationUs,int rate,int channels) throws IOException {
        if(channels<1||channels>6||rate<8000||rate>96000||durationUs<=0)
            throw new IOException("系统 AAC 无法按原采样率和声道数转码。");
        double ceiling=Math.min(Math.min(160000L*channels,6L*rate*channels),
                .96*bytes*8000000d/(durationUs+2048e6/rate));
        for(int k:LADDER)if(k>=16*channels&&k*1000<=ceiling)return k*1000;
        throw new IOException("无法在当前上限内保留采样率和声道数，请提高上限。");
    }
    long finalLimit(long outputSize) {
        return mode==PROPORTIONAL?share(outputSize,original,input):budget;
    }
    // Tighten just the audio budget for an already encoded video. A <= r*(V+A)
    // becomes A <= r*V/(1-r). Using the old total here would overshoot again.
    long retryLimit(long nonAudio,long cap) {
        if(nonAudio<0||cap<=nonAudio)return 0;
        long room=cap-1-nonAudio;
        if(mode==PROPORTIONAL&&original<input)
            return Math.min(room,share(nonAudio,original,input-original));
        return Math.min(room,budget);
    }
    void verify(long size,long audio) throws IOException {
        if(audio>finalLimit(size))throw new IOException("实测音频超过所选策略的预算，未交付。请提高上限或更改音频策略。");
    }
}
