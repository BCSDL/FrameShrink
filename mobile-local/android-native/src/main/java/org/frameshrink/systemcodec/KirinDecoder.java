package org.frameshrink.systemcodec;

import android.media.MediaCodec;
import android.media.metrics.LogSessionId;
import android.util.Log;
import android.view.Surface;
import androidx.media3.common.Format;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.decoder.DecoderInputBuffer;
import androidx.media3.transformer.Codec;
import androidx.media3.transformer.ExportException;
import java.nio.ByteBuffer;

/** The Kirin 980/API 29 decoder dropped four frames from a 120-frame AVC
 * or HEVC stream with Media3's usual pending-frame count. Allow a single
 * rendered surface frame to be pending without modifying source packets. */
@UnstableApi
final class KirinDecoder implements Codec.DecoderFactory {
    private final Codec.DecoderFactory delegate;
    KirinDecoder(Codec.DecoderFactory delegate){this.delegate=delegate;}
    public Codec createForVideoDecoding(Format f,Surface surface,boolean hdr,LogSessionId session)throws ExportException {
        return new Ordered(delegate.createForVideoDecoding(f,surface,hdr,session));
    }
    public Codec createForAudioDecoding(Format f,LogSessionId session)throws ExportException {
        return delegate.createForAudioDecoding(f,session);
    }
    private static final class Ordered implements Codec {
        private final Codec inner;
        private int queued,released,rendered;
        private long first=-1,last=-1;
        Ordered(Codec inner){this.inner=inner;}
        public Format getConfigurationFormat(){return inner.getConfigurationFormat();}
        public String getName(){return inner.getName();}
        public Surface getInputSurface(){return inner.getInputSurface();}
        public int getMaxPendingFrameCount(){return 1;}
        public boolean maybeDequeueInputBuffer(DecoderInputBuffer b)throws ExportException{return inner.maybeDequeueInputBuffer(b);}
        public void queueInputBuffer(DecoderInputBuffer b)throws ExportException{
            if(!b.isEndOfStream())queued++;
            inner.queueInputBuffer(b);
        }
        public void signalEndOfInputStream()throws ExportException{inner.signalEndOfInputStream();}
        public Format getInputFormat()throws ExportException{return inner.getInputFormat();}
        public Format getOutputFormat()throws ExportException{return inner.getOutputFormat();}
        public ByteBuffer getOutputBuffer()throws ExportException{return inner.getOutputBuffer();}
        public MediaCodec.BufferInfo getOutputBufferInfo()throws ExportException{
            MediaCodec.BufferInfo info=inner.getOutputBufferInfo();
            if(info!=null){if(first<0)first=info.presentationTimeUs;last=info.presentationTimeUs;}
            return info;
        }
        public void releaseOutputBuffer(boolean render)throws ExportException{released++;if(render)rendered++;inner.releaseOutputBuffer(render);}
        public void releaseOutputBuffer(long timeNs)throws ExportException{released++;rendered++;inner.releaseOutputBuffer(timeNs);}
        public boolean isEnded(){return inner.isEnded();}
        public void release(){
            Log.i("FrameShrinkExport","decoder="+inner.getName()+" queued="+queued+" released="+released+" rendered="+rendered+" first="+first+" last="+last);
            inner.release();
        }
    }
}
