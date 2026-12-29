package org.frameshrink.systemcodec;

import java.io.*;
import java.math.BigDecimal;
import java.math.BigInteger;
import java.nio.ByteBuffer;
import java.util.*;
import java.util.function.BooleanSupplier;

/** Edits ordinary self-contained ISO media in a private copy. Original sample payloads stay in place. */
final class Mp4Edit {
    private static final int MAX_MOOV = 48 * 1024 * 1024;
    static final class Rate {
        final long n, d;
        Rate(long n, long d) throws IOException {
            if (n <= 0 || d <= 0)
                throw bad("倍速必须大于零。");
            long g = gcd(n, d);
            this.n = n / g;
            this.d = d / g;
        }
        static Rate parse(String text) throws IOException {
            try {
                String[] parts = text.trim().split("/", -1);
                if (text.length() > 40 || parts.length > 2)
                    throw new ArithmeticException();
                BigDecimal a = new BigDecimal(parts[0].trim()),
                           b = parts.length == 2 ? new BigDecimal(parts[1].trim()) : BigDecimal.ONE;
                if (a.signum() <= 0 || b.signum() <= 0 || Math.abs((long) a.scale()) > 12
                        || Math.abs((long) b.scale()) > 12)
                    throw new ArithmeticException();
                int scale = Math.max(0, Math.max(a.scale(), b.scale()));
                BigInteger num = a.movePointRight(scale).toBigIntegerExact(),
                           den = b.movePointRight(scale).toBigIntegerExact(), g = num.gcd(den);
                num = num.divide(g);
                den = den.divide(g);
                if (num.bitLength() > 63 || den.bitLength() > 63)
                    throw new ArithmeticException();
                return new Rate(num.longValue(), den.longValue());
            } catch (RuntimeException e) {
                throw bad("请输入正倍数，例如 0.5、2 或 3/2。");
            }
        }
        boolean identity() {
            return n == d;
        }
        double value() {
            return (double) n / d;
        }
        long scaled(long v) {
            return BigDecimal.valueOf(v)
                    .multiply(BigDecimal.valueOf(d))
                    .divide(BigDecimal.valueOf(n), 0, java.math.RoundingMode.HALF_UP)
                    .longValueExact();
        }
    }
    private static IOException bad(String s) {
        return new IOException(s);
    }
    private static long gcd(long a, long b) {
        while (b != 0) {
            long rem = a % b;
            a = b;
            b = rem;
        }
        return a;
    }
    private static final class Timebase {
        final long scale, mult;
        Timebase(long old, Rate r) throws IOException {
            if (old <= 0)
                throw bad("时间刻度无效。");
            long g = gcd(old, r.d);
            scale = Math.multiplyExact(old / g, r.n);
            mult = r.d / g;
            if (scale > Integer.MAX_VALUE)
                throw bad("此倍速超过容器可精确表示的时间刻度。");
        }
    }
    static final class Box {
        final String kind;
        byte[] data;
        List<Box> children;
        Box(String k, byte[] d) {
            kind = k;
            data = d;
        }
        List<Box> items() throws IOException {
            if (children == null) {
                children = new ArrayList<>();
                int pos = 0;
                while (pos < data.length) {
                    check(data, pos, 8);
                    long len = u32(data, pos);
                    String k = type(data, pos + 4);
                    int header = 8;
                    if (len == 1) {
                        len = i64(data, pos + 8);
                        header = 16;
                    }
                    if (len == 0)
                        len = data.length - pos;
                    if (len < header || len > data.length - pos)
                        throw bad("MP4 子结构越界。");
                    children.add(new Box(k, Arrays.copyOfRange(data, pos + header, pos + (int) len)));
                    pos += (int) len;
                }
                data = null;
            }
            return children;
        }
        Box one(String k) throws IOException {
            Box match = null;
            for (Box b : items())
                if (b.kind.equals(k)) {
                    if (match != null)
                        throw bad("重复的 MP4 " + k);
                    match = b;
                }
            return match;
        }
        Box need(String k) throws IOException {
            Box b = one(k);
            if (b == null)
                throw bad("缺少 MP4 " + k);
            return b;
        }
        int length() throws IOException {
            int size = 8;
            if (children == null)
                return Math.addExact(size, data.length);
            for (Box b : children) size = Math.addExact(size, b.length());
            return size;
        }
        void write(DataOutput out) throws IOException {
            out.writeInt(length());
            out.writeBytes(kind);
            if (children == null)
                out.write(data);
            else
                for (Box b : children) b.write(out);
        }
    }
    private static void check(byte[] b, int p, int size) throws IOException {
        if (p < 0 || size < 0 || p > b.length - size)
            throw bad("MP4 字段不完整。");
    }
    private static long u32(byte[] b, int p) throws IOException {
        check(b, p, 4);
        return Integer.toUnsignedLong(ByteBuffer.wrap(b, p, 4).getInt());
    }
    private static long i64(byte[] b, int p) throws IOException {
        check(b, p, 8);
        return ByteBuffer.wrap(b, p, 8).getLong();
    }
    private static String type(byte[] b, int p) throws IOException {
        check(b, p, 4);
        return new String(b, p, 4, java.nio.charset.StandardCharsets.ISO_8859_1);
    }
    private static void put32(byte[] b, int p, long v) throws IOException {
        check(b, p, 4);
        if (v < 0 || v > 0xffffffffL)
            throw bad("MP4 时间或偏移超出范围。");
        ByteBuffer.wrap(b, p, 4).putInt((int) v);
    }
    private static void put64(byte[] b, int p, long v) throws IOException {
        check(b, p, 8);
        ByteBuffer.wrap(b, p, 8).putLong(v);
    }
    private static int version(Box box) throws IOException {
        check(box.data, 0, 4);
        int v = box.data[0];
        if (v < 0 || v > 1)
            throw bad("不支持的 " + box.kind + " 版本。");
        return v;
    }
    private static int clockOffset(Box b) throws IOException {
        return version(b) == 1 ? 20 : 12;
    }
    private static long clock(Box b) throws IOException {
        return u32(b.data, clockOffset(b));
    }
    private static long ticks(Box b, int offset) throws IOException {
        return version(b) == 1 ? i64(b.data, offset) : u32(b.data, offset);
    }
    private static void setTicks(Box b, int offset, long n) throws IOException {
        if (n < 0)
            throw bad("MP4 时长无效。");
        if (version(b) == 1)
            put64(b.data, offset, n);
        else
            put32(b.data, offset, n);
    }
    private static int tkDuration(Box b) throws IOException {
        return version(b) == 1 ? 28 : 20;
    }
    private static String handler(Box tr) throws IOException {
        return type(tr.need("mdia").need("hdlr").data, 8);
    }
    private static Box table(Box tr) throws IOException {
        return tr.need("mdia").need("minf").need("stbl");
    }
    boolean plainAvForCompression() throws IOException {
        Box udta = moov.one("udta");
        return tracks.size() == 1 + audio.size() && (udta == null || udta.one("chpl") == null);
    }
    private static void stop(BooleanSupplier stopped) throws IOException {
        if (stopped.getAsBoolean())
            throw bad("已取消。");
    }

    final File file;
    final Box moov;
    final long moovOffset;
    final int moovHeader;
    final boolean openEndedMdat;
    final List<Box> tracks = new ArrayList<>();
    final List<Box> videos = new ArrayList<>(), audio = new ArrayList<>();
    Mp4Edit(File f) throws IOException {
        file = f;
        Box movie = null;
        long at = -1;
        int head = 0;
        boolean mdat = false, open = false;
        try (RandomAccessFile in = new RandomAccessFile(f, "r")) {
            long size = in.length();
            for (long p = 0; p < size;) {
                in.seek(p);
                long n = Integer.toUnsignedLong(in.readInt());
                byte[] name = new byte[4];
                in.readFully(name);
                String k = type(name, 0);
                int h = 8;
                if (n == 1) {
                    n = in.readLong();
                    h = 16;
                }
                if (n == 0) {
                    open = k.equals("mdat");
                    n = size - p;
                }
                if (n < h || n > size - p)
                    throw bad("MP4 结构越界。");
                if (k.equals("moov")) {
                    if (movie != null || n - h > MAX_MOOV)
                        throw bad("MP4 索引过大或重复。");
                    byte[] bytes = new byte[(int) n - h];
                    in.readFully(bytes);
                    movie = new Box(k, bytes);
                    at = p;
                    head = h;
                }
                if (k.equals("mdat"))
                    mdat = true;
                if (k.equals("moof") || k.equals("sidx") || k.equals("mfra"))
                    throw bad("暂不支持分片 MP4。");
                p += n;
            }
        }
        if (movie == null || !mdat || movie.one("mvex") != null)
            throw bad("需要普通非分片 MP4。");
        moov = movie;
        moovOffset = at;
        moovHeader = head;
        openEndedMdat = open;
        for (Box tr : moov.items())
            if (tr.kind.equals("trak")) {
                tracks.add(tr);
                String h = handler(tr);
                if (h.equals("vide"))
                    videos.add(tr);
                if (h.equals("soun"))
                    audio.add(tr);
            }
        if (videos.size() != 1)
            throw bad("需要一条主视频轨。");
    }
    // Validate self-contained sample tables before and after native encoding.
    // No per-packet ffprobe output is retained in the Java heap.
    static long sampleBytes(Box track) throws IOException {
        Box st=table(track),size=st.need("stsz");
        byte[] fmt=st.need("stsd").data;
        if(u32(fmt,4)!=1 || st.one("senc")!=null || type(fmt,12).matches("enca|encv"))
            throw bad("不支持加密轨道或动态切换样本描述。");
        long n=u32(size.data,8),fixed=u32(size.data,4);
        if(n<=0 || (fixed==0 && n*4!=size.data.length-12))throw bad("无效的样本大小表。");
        if(fixed>0)return Math.multiplyExact(n,fixed);
        long sum=0;
        for(int i=0;i<n;i++)sum+=u32(size.data,12+i*4);
        return sum;
    }

    static long frameCount(Box track) throws IOException {return u32(table(track).need("stsz").data,8);}
    static long videoClock(Box track) throws IOException {return clock(track.need("mdia").need("mdhd"));}

    byte[] codecConfig()throws IOException{
        byte[] body=table(videos.get(0)).need("stsd").data;
        for(int p=94;p<body.length;){
            long length=u32(body,p);
            if(length<8||length>body.length-p)throw bad("无效的视频配置。");
            String kind=type(body,p+4);
            if(kind.equals("avcC")||kind.equals("hvcC"))return Arrays.copyOfRange(body,p,p+(int)length);
            p+=(int)length;
        }
        throw bad("分段缺失编码配置。");
    }
    // Reorder only the few frames around each B-frame group. Compare relative
    // presentation timestamps in original video ticks, independent of DTS.
    static byte[] presentation(Box video) throws IOException {
        return presentation(video,null);
    }
    static byte[] presentation(Box video,java.util.function.LongConsumer timestamps) throws IOException {
        Box st=table(video),times=st.need("stts"),ct=st.one("ctts");
        long expected=frameCount(video);
        if(expected>100_000_000)throw bad("视频帧数太多，无法核验。");
        int n=rows(times,8),entries=ct==null?0:rows(ct,8),current=0;
        long dts=0,remaining=0,offset=0,frames=0,first=Long.MIN_VALUE;
        PriorityQueue<Long> queue=new PriorityQueue<>();
        java.security.MessageDigest digest=digest();
        ByteBuffer stamp=ByteBuffer.allocate(8);
        for(int i=0;i<n;i++){
            long count=u32(times.data,8+i*8),delta=u32(times.data,12+i*8);
            if(count>expected-frames)throw bad("视频帧数与时码不符。");
            frames+=count;
            for(long j=0;j<count;j++){
                if(ct!=null) {
                    if(remaining==0){
                        if(current>=entries)throw bad("视频显示时码不完整。");
                        remaining=u32(ct.data,8+current*8);offset=u32(ct.data,12+current*8);
                        if(version(ct)==1)offset=(int)offset;
                        current++;
                    }
                    if(--remaining<0)throw bad("视频显示时码无效。");
                }
                queue.add(Math.addExact(dts,offset));dts=Math.addExact(dts,delta);
                if(queue.size()>64){
                    long next=queue.remove();
                    if(first==Long.MIN_VALUE)first=next;
                    digest.update(stamp.putLong(0,next-first).array());
                    if(timestamps!=null)timestamps.accept(next-first);
                }
            }
        }
        if(remaining!=0 || current!=entries || frames!=expected)throw bad("视频时码不完整。");
        while(!queue.isEmpty()){
            long next=queue.remove();
            if(first==Long.MIN_VALUE)first=next;
            digest.update(stamp.putLong(0,next-first).array());
            if(timestamps!=null)timestamps.accept(next-first);
        }
        return digest.digest();
    }
    private static java.security.MessageDigest digest(){
        try{return java.security.MessageDigest.getInstance("SHA-256");}
        catch(java.security.NoSuchAlgorithmException e){throw new AssertionError(e);}
    }
    byte[] audioFingerprint(Box track,BooleanSupplier stopped) throws IOException {
        return inspectPackets(track,stopped,null);
    }
    void checkVideo(boolean hevc,String hdr,BooleanSupplier stopped)throws IOException{
        HdrGuard guard=new HdrGuard(hevc);
        inspectPackets(videos.get(0),stopped,guard);
        guard.checkStatic(hdr);
    }
    private byte[] inspectPackets(Box track,BooleanSupplier stopped,HdrGuard guard) throws IOException {
        java.security.MessageDigest hash=digest();
        Box st=table(track),sz=st.need("stsz"),runs=st.need("stsc"),offsets=st.one("co64");
        if(offsets==null)offsets=st.need("stco");
        int nalWidth=guard==null?0:guard.configuration(st.need("stsd").data);
        int width=offsets.kind.equals("co64")?8:4,chunks=rows(offsets,width),n=rows(runs,12),run=0;
        if(n<1||u32(runs.data,8)!=1)throw bad("缺少媒体区块索引。");
        hash.update(sz.data);
        hash.update(st.need("stts").data);
        long samples=u32(sz.data,8),fixed=u32(sz.data,4),used=0;
        try(RandomAccessFile in=new RandomAccessFile(file,"r")){
            byte[] buffer=new byte[65536];
            for(int i=0;i<chunks;i++){
                if(run+1<n && u32(runs.data,8+12*(run+1))==i+1)run++;
                long count=u32(runs.data,12+12*run);
                if(count>samples-used)throw bad("媒体区块样本数不符。");
                long bytes=Math.multiplyExact(fixed,count);
                if(fixed==0)for(long j=0;j<count;j++)bytes+=u32(sz.data,12+4*(int)(used+j));
                used+=count;
                long offset=width==8?i64(offsets.data,8+i*8):u32(offsets.data,8+i*4);
                if(offset<0 || bytes>in.length()-offset)throw bad("媒体数据越界。");
                in.seek(offset);
                if(guard!=null){
                    for(long j=used-count;j<used;j++){
                        stop(stopped);
                        long length=fixed==0?u32(sz.data,12+4*(int)j):fixed;
                        if(length<=0||length>32*1024*1024)throw bad("视频包大小异常。");
                        int len=(int)length;
                        if(len>buffer.length)buffer=new byte[Math.max(len,buffer.length*2)];
                        in.readFully(buffer,0,len);
                        guard.sample(buffer,len,nalWidth);
                    }
                    continue;
                }
                while(bytes>0){
                    stop(stopped);
                    int len=(int)Math.min(buffer.length,bytes);
                    in.readFully(buffer,0,len);hash.update(buffer,0,len);bytes-=len;
                }
            }
        }
        if(used!=samples)throw bad("轨道样本缺失。");
        return hash.digest();
    }
    private static int[] compose(int[] m, int[] a) {
        return new int[] {m[0] * a[0] + m[1] * a[2], m[0] * a[1] + m[1] * a[3], m[2] * a[0] + m[3] * a[2],
                m[2] * a[1] + m[3] * a[3]};
    }
    private static long shift(int a, int c, long w, long h) {
        return -Math.min(0, a * w) - Math.min(0, c * h);
    }
    void orient(int angle, int mirror) throws IOException {
        Box mvhd = moov.need("mvhd");
        int mvMatrix = version(mvhd) == 1 ? 48 : 36;
        int[] identity = {65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30};
        for (int j = 0; j < 9; j++)
            if ((int) u32(mvhd.data, mvMatrix + j * 4) != identity[j])
                throw bad("文件含额外的电影显示矩阵。");
        Box tk = videos.get(0).need("tkhd");
        int off = version(tk) == 1 ? 52 : 40;
        int[] v = new int[9];
        for (int j = 0; j < 9; j++) v[j] = (int) u32(tk.data, off + j * 4);
        int[] m = {v[0] / 65536, v[1] / 65536, v[3] / 65536, v[4] / 65536};
        for (int k : new int[] {0, 1, 3, 4})
            if (v[k] % 65536 != 0 || Math.abs((long) v[k]) > 65536)
                throw bad("不支持自定义缩放。");
        if (v[2] != 0 || v[5] != 0 || v[8] != 1 << 30 || m[0] * m[0] + m[1] * m[1] != 1
                || m[2] * m[2] + m[3] * m[3] != 1 || m[0] * m[2] + m[1] * m[3] != 0)
            throw bad("不支持原片的自定义显示矩阵。");
        long w = u32(tk.data, off + 36), h = u32(tk.data, off + 40);
        boolean translated = v[6] != 0 || v[7] != 0;
        if (translated && (v[6] != shift(m[0], m[2], w, h) || v[7] != shift(m[1], m[3], w, h)))
            throw bad("不支持额外的画面平移。");
        for (int i = 0; i < angle; i += 90) m = compose(m, new int[] {0, 1, -1, 0});
        if (mirror != 0)
            m = compose(m, mirror == 1 ? new int[] {-1, 0, 0, 1} : new int[] {1, 0, 0, -1});
        int[] result = {m[0] * 65536, m[1] * 65536, 0, m[2] * 65536, m[3] * 65536, 0,
                translated ? Math.toIntExact(shift(m[0], m[2], w, h)) : 0,
                translated ? Math.toIntExact(shift(m[1], m[3], w, h)) : 0, 1 << 30};
        // Locate original tkhd without rebuilding the movie atom or moving any other byte.
        try (RandomAccessFile io = new RandomAccessFile(file, "rw")) {
            long pos = moovOffset + moovHeader;
            for (Box b : moov.items()) {
                int header = onDiskHeader(io, pos);
                long len = onDiskLength(io, pos, file.length());
                if (b == videos.get(0)) {
                    long q = pos + header;
                    for (Box child : b.items()) {
                        int hlen = onDiskHeader(io, q);
                        if (child == tk) {
                            io.seek(q + hlen + off);
                            for (int value : result) io.writeInt(value);
                            io.seek(q + hlen + off);
                            for (int value : result)
                                if (io.readInt() != value)
                                    throw bad("显示矩阵写入校验失败。");
                            return;
                        }
                        q += onDiskLength(io, q, pos + len);
                    }
                }
                pos += len;
            }
        }
        throw bad("无法定位原显示矩阵。");
    }
    private static int onDiskHeader(RandomAccessFile f, long p) throws IOException {
        f.seek(p);
        return f.readInt() == 1 ? 16 : 8;
    }
    private static long onDiskLength(RandomAccessFile f, long p, long limit) throws IOException {
        f.seek(p);
        long len = Integer.toUnsignedLong(f.readInt());
        if (len == 1) {
            f.skipBytes(4);
            len = f.readLong();
        }
        return len == 0 ? limit - p : len;
    }

    private static int rows(Box b, int stride) throws IOException {
        long n = u32(b.data, 4);
        if (n > (b.data.length - 8) / stride || n * stride + 8 != b.data.length)
            throw bad("不支持的 " + b.kind + " 表。");
        return (int) n;
    }
    private static void timeTable(Box list, long mult, boolean signed) throws IOException {
        if (mult == 1 || list == null)
            return;
        for (int i = 0, n = rows(list, 8); i < n; i++) {
            int off = 12 + 8 * i;
            long raw = u32(list.data, off);
            if (signed&& version(list) == 1)
                ByteBuffer.wrap(list.data, off, 4).putInt(Math.toIntExact(Math.multiplyExact((int) raw, mult)));
            else
                put32(list.data, off, Math.multiplyExact(raw, mult));
        }
    }
    private static void editList(Box tr, long movieMult, long mediaMult) throws IOException {
        Box ed = tr.one("edts");
        if (ed == null)
            return;
        Box el = ed.need("elst");
        int v = version(el), stride = v == 1 ? 20 : 12;
        for (int i = 0, n = rows(el, stride); i < n; i++) {
            int off = 8 + i * stride;
            setTicks(el, off, Math.multiplyExact(ticks(el, off), movieMult));
            off += v == 1 ? 8 : 4;
            long t = v == 1 ? i64(el.data, off) : (int) u32(el.data, off);
            if (t >= 0) {
                t = Math.multiplyExact(t, mediaMult);
                if (v == 1)
                    put64(el.data, off, t);
                else
                    ByteBuffer.wrap(el.data, off, 4).putInt(Math.toIntExact(t));
            }
        }
    }
    private static void checkPlainTrack(Box tr) throws IOException {
        String h = handler(tr);
        Box st = table(tr);
        if (!Arrays.asList("vide", "soun", "text", "sbtl", "subt").contains(h))
            throw bad("含有无法安全变速的数据轨 " + h + "。");
        byte[] fmt = st.need("stsd").data;
        if (u32(fmt, 4) != 1)
            throw bad("不支持动态切换的样本描述。");
        String sample = type(fmt, 12);
        if (sample.equals("enca") || sample.equals("encv") || st.one("senc") != null)
            throw bad("不支持加密轨道。");
        if (h.equals("soun") && !sample.equals("mp4a"))
            throw bad("系统音频变速当前需要 AAC。");
        if (!h.equals("vide") && !h.equals("soun") && !sample.equals("tx3g") && !sample.equals("text"))
            throw bad("不支持该字幕格式的内部时码。");
        Box dref = tr.need("mdia").need("minf").need("dinf").need("dref");
        byte[] refs = dref.data;
        if (u32(refs, 4) != 1 || !type(refs, 12).equals("url ") || (u32(refs, 16) & 1) == 0)
            throw bad("不支持引用其他文件的轨道。");
    }
    private void checkSubtitleSamples(Box tr, BooleanSupplier stopped) throws IOException {
        Box st = table(tr);
        if (!type(st.need("stsd").data, 12).equals("tx3g"))
            return;
        Box stsc = st.need("stsc"), sizes = st.need("stsz"), offsets = st.one("co64");
        if (offsets == null)
            offsets = st.need("stco");
        int step = offsets.kind.equals("co64") ? 8 : 4, chunks = rows(offsets, step), runs = rows(stsc, 12);
        long fixed = u32(sizes.data, 4), total = u32(sizes.data, 8);
        if (runs == 0 || u32(stsc.data, 8) != 1 || total > Integer.MAX_VALUE
                || fixed == 0 && total * 4 != sizes.data.length - 12)
            throw bad("字幕索引无效。");
        int run = 0, idx = 0;
        try (RandomAccessFile input = new RandomAccessFile(file, "r")) {
            for (int chunk = 1; chunk <= chunks; chunk++) {
                if (run + 1 < runs && u32(stsc.data, 8 + 12 * (run + 1)) == chunk)
                    run++;
                long count = u32(stsc.data, 12 + 12 * run);
                if (count > total - idx)
                    throw bad("字幕样本计数无效。");
                int at = 8 + (chunk - 1) * step;
                long pos = step == 8 ? i64(offsets.data, at) : u32(offsets.data, at);
                for (int j = 0; j < count; j++, idx++) {
                    stop(stopped);
                    long len = fixed == 0 ? u32(sizes.data, 12 + 4 * idx) : fixed;
                    if (len < 2 || len > 2 * 1024 * 1024 || pos < 0 || pos > file.length() - len)
                        throw bad("字幕样本无效。");
                    input.seek(pos);
                    long p = pos + 2 + input.readUnsignedShort(), end = pos + len;
                    if (p > end)
                        throw bad("字幕文本长度无效。");
                    while (p < end) {
                        if (p > end - 8)
                            throw bad("字幕效果不完整。");
                        input.seek(p);
                        long n = Integer.toUnsignedLong(input.readInt());
                        byte[] tag = new byte[4];
                        input.readFully(tag);
                        if (n < 8 || n > end - p
                                || !Arrays.asList("styl", "hlit", "hclr", "href", "tbox", "blnk", "frcd")
                                            .contains(type(tag, 0)))
                            throw bad("字幕含独立的内部时间指令，无法安全变速。");
                        p += n;
                    }
                    pos = end;
                }
            }
        }
        if (idx != total)
            throw bad("字幕索引未覆盖全部样本。");
    }
    boolean prepare(Rate speed, BooleanSupplier stopped,boolean nativeAudio) throws IOException {
        if (speed.identity())
            return false;
        if (openEndedMdat)
            throw bad("暂不支持延伸至文件末尾且无长度字段的 mdat。");
        if (audio.size() > (nativeAudio?32:1))
            throw bad("系统变速支持单条 AAC。64 位设备可勾选 CPU 软解软编处理最多 32 条 AAC。");
        for (Box tr : tracks) {
            checkPlainTrack(tr);
            checkSubtitleSamples(tr, stopped);
        }
        for(Box track:audio) {
            Box ed = track.one("edts");
            if (ed != null) {
                Box el = ed.need("elst");
                int stride = version(el) == 1 ? 20 : 12, n = rows(el, stride);
                if (n > 2 || n == 0)
                    throw bad("无法验证此音轨的多段编辑。");
                for (int i = 0; i < n; i++) {
                    int p = 8 + i * stride;
                    long t = stride == 20 ? i64(el.data, p + 8) : (int) u32(el.data, p + 4);
                    if ((i < n - 1) != (t == -1) || u32(el.data, p + stride - 4) != 65536)
                        throw bad("无法验证此音轨的编辑列表。");
                    if (t >= 0 && t > 4096)
                        throw bad("系统版暂不支持在轨道内部裁切过的音频。");
                }
            }
        }
        return !audio.isEmpty();
    }
    boolean hasDelayedAudio() throws IOException {
        if(audio.isEmpty())return false;
        Box ed = audio.get(0).one("edts");
        if (ed == null) return false;
        Box el = ed.need("elst");
        int stride = version(el) == 1 ? 20 : 12;
        return rows(el, stride)==2 && ticks(el,8)>0;
    }

    /** Create a standalone AAC input whose clock starts at zero. Media3 otherwise
     * synthesizes leading silence on some devices, especially at fractional speed.
     * Reuse the AAC samples and decode start edit. Restore its display offset on
     * the final video timeline only after the audio has been stretched. */
    void writeUndelayedAudio(File dst, BooleanSupplier stopped) throws IOException {
        Box movie=moov.need("mvhd"), track=audio.get(0), tk=track.need("tkhd"), el=track.need("edts").need("elst");
        int stride=version(el)==1?20:12;
        byte[] edit=new byte[8+stride];System.arraycopy(el.data,0,edit,0,8);
        put32(edit,4,1);
        System.arraycopy(el.data,8+stride,edit,8,stride);
        Box onlyEdit=new Box("elst",edit);
        long duration=ticks(onlyEdit,8);
        Box audioTk=new Box("tkhd",tk.data.clone()); setTicks(audioTk,tkDuration(audioTk),duration);
        Box audioMv=new Box("mvhd",movie.data.clone());setTicks(audioMv,clockOffset(audioMv)+4,duration);
        Box outMoov=new Box("moov",new byte[0]),outTrack=new Box("trak",new byte[0]);
        Box edts=new Box("edts",new byte[0]);edts.items().add(onlyEdit);
        Box mdia=new Box("mdia",new byte[0]),minf=new Box("minf",new byte[0]),stbl=new Box("stbl",new byte[0]);
        for (Box c:track.need("mdia").items())if(!c.kind.equals("minf"))mdia.items().add(c);
        for (Box c:track.need("mdia").need("minf").items())if(!c.kind.equals("stbl"))minf.items().add(c);
        Box table=table(track), offsets=table.one("co64");if(offsets==null)offsets=table.need("stco");
        for(Box c:table.items())if(c!=offsets)stbl.items().add(c);
        int width=offsets.kind.equals("co64")?8:4,chunks=rows(offsets,width);
        byte[] moved=new byte[8+Math.multiplyExact(chunks,8)];put32(moved,4,chunks);
        stbl.items().add(new Box("co64",moved));minf.items().add(stbl);mdia.items().add(minf);
        outTrack.items().addAll(Arrays.asList(audioTk,edts,mdia)); outMoov.items().addAll(Arrays.asList(audioMv,outTrack));
        Box stsc=table.need("stsc"), stsz=table.need("stsz");
        int runs=rows(stsc,12), index=0, run=0;
        if(runs<1||u32(stsc.data,8)!=1)throw bad("缺少 AAC 区块索引。");
        long samples=u32(stsz.data,8),fixed=u32(stsz.data,4);
        if(samples>Integer.MAX_VALUE || fixed==0&&samples*4!=stsz.data.length-12)throw bad("AAC 样本数无效。");
        try(RandomAccessFile in=new RandomAccessFile(file,"r");RandomAccessFile out=new RandomAccessFile(dst,"rw")){
            out.setLength(0);out.writeInt(24);out.writeBytes("ftypisom");out.writeInt(0);out.writeBytes("isommp42");
            long mdat=out.getFilePointer();out.writeInt(1);out.writeBytes("mdat");out.writeLong(0);
            byte[] buf=new byte[65536];
            for(int i=0;i<chunks;i++){
                if(run+1<runs && u32(stsc.data,8+12*(run+1))==i+1)run++;
                long count=u32(stsc.data,12+12*run),length=0,offset=width==8?i64(offsets.data,8+8*i):u32(offsets.data,8+4*i);
                if(count>samples-index)throw bad("AAC 样本范围无效。");
                for(int j=0;j<count;j++,index++)length=Math.addExact(length,fixed==0?u32(stsz.data,12+4*index):fixed);
                if(offset<0||length>in.length()-offset)throw bad("AAC 数据位置无效。");
                put64(moved,8+8*i,out.getFilePointer());in.seek(offset);
                for(long left=length;left>0;){stop(stopped);int n=(int)Math.min(buf.length,left);in.readFully(buf,0,n);out.write(buf,0,n);left-=n;}
            }
            if(index!=samples)throw bad("AAC 样本未完整复制。");
            long end=out.getFilePointer();out.seek(mdat+8);out.writeLong(end-mdat);out.seek(end);outMoov.write(out);
        }
    }
    private static long convert(long t, long in, long out) {
        return BigDecimal.valueOf(t)
                .multiply(BigDecimal.valueOf(out))
                .divide(BigDecimal.valueOf(in), 0, java.math.RoundingMode.HALF_UP)
                .longValueExact();
    }
    private static Box childAudio(File temp) throws IOException {
        try (RandomAccessFile in = new RandomAccessFile(temp, "r")) {
            for (long p = 0; p < in.length();) {
                long n = onDiskLength(in, p, in.length());
                int h = onDiskHeader(in, p);
                if (n < h || n > in.length() - p)
                    throw bad("音轨容器损坏。");
                in.seek(p + 4);
                if (in.readInt() == 0x6d6f6f76) {
                    if (n - h > MAX_MOOV)
                        throw bad("音轨索引过大。");
                    byte[] data = new byte[(int) n - h];
                    in.seek(p + h);
                    in.readFully(data);
                    Box box = new Box("moov", data);
                    Box tr = null;
                    for (Box b : box.items())
                        if (b.kind.equals("trak")) {
                            if (tr != null || !handler(b).equals("soun"))
                                throw bad("音频处理生成了额外轨道。");
                            tr = b;
                        }
                    if (tr == null)
                        throw bad("系统未生成音频轨道。");
                    return box;
                }
                p += n;
            }
        }
        throw bad("系统音轨缺少索引。");
    }
    // FFmpeg writes one mdat and one edit starting at the encoder delay.
    // Keep counts in the audio timescale so short 44.1 kHz clips stay exact.
    static long[] encodedAudio(File file, int sampleRate) throws IOException {
        Box track=childAudio(file).need("trak");
        Box mdhd=track.need("mdia").need("mdhd"),edit=track.need("edts").need("elst");
        int wide=version(edit)==1?8:4;
        long count=u32(table(track).need("stsz").data,8);
        if(clock(mdhd)!=sampleRate || rows(edit,2*wide+4)!=1 || count==0)
            throw bad("无法验证音轨时基、样本数或编码延迟。");
        long skip=ticks(edit,8+wide);
        if(skip<1||skip>8192)throw bad("音频编码延迟超出支持范围。");
        return new long[]{audioData(file)[1], count, skip};
    }
    private static void replaceChild(Box parent, Box replacement) throws IOException {
        Box b = parent.need(replacement.kind);
        parent.items().set(parent.items().indexOf(b), replacement);
    }
    private static long[] audioData(File path) throws IOException {
        long[] range = null;
        try (RandomAccessFile in = new RandomAccessFile(path, "r")) {
            for (long p = 0, size = in.length(); p < size;) {
                long n = onDiskLength(in, p, size);
                int h = onDiskHeader(in, p);
                if (n < h || n > size - p)
                    throw bad("临时音轨数据块不完整。");
                in.seek(p + 4);
                if (in.readInt() == 0x6d646174) {
                    if (range != null)
                        throw bad("系统返回多段音频数据块。");
                    range = new long[] {p + h, n - h};
                }
                p += n;
            }
        }
        if (range == null || range[1] <= 0)
            throw bad("系统未输出音频数据。");
        return range;
    }
    private static void moveOffsets(Box st, long origin, long[] range) throws IOException {
        Box offs = st.one("co64");
        if (offs == null)
            offs = st.need("stco");
        boolean wide = offs.kind.equals("co64");
        int stride = wide ? 8 : 4, n = rows(offs, stride);
        ByteBuffer out = ByteBuffer.allocate(Math.addExact(8, Math.multiplyExact(n, 8)));
        out.putInt(0).putInt(n);
        for (int i = 0; i < n; i++) {
            long offset = wide ? i64(offs.data, 8 + i * 8) : u32(offs.data, 8 + i * 4);
            if (offset < range[0] || offset - range[0] >= range[1])
                throw bad("重编码音频位置异常。");
            out.putLong(Math.addExact(origin, offset - range[0]));
        }
        st.items().set(st.items().indexOf(offs), new Box("co64", out.array()));
    }
    private void replaceAudio(Box tr, Box generated, long origin, long[] range, long outScale, long targetTicks)
            throws IOException {
        Box newTr = generated.need("trak");
        Box fresh = table(newTr);
        byte[] previous = table(tr).need("stsd").data, current = fresh.need("stsd").data;
        check(previous, 32, 12);
        check(current, 32, 12);
        if (!type(current, 12).equals("mp4a") || u32(previous, 40) != u32(current, 40)
                || previous[32] != current[32] || previous[33] != current[33])
            throw bad("系统改变了 AAC 轨道的采样率或声道。");
        moveOffsets(fresh, origin, range);
        Box md = tr.need("mdia"), other = newTr.need("mdia").need("mdhd");
        Box old = md.need("mdhd");
        long mediaScale = clock(other);
        put32(old.data, clockOffset(old), mediaScale);
        setTicks(old, clockOffset(old) + 4, ticks(other, clockOffset(other) + 4));
        replaceChild(md.need("minf"), fresh);
        // Preserve the original audible start and length. Replace the source encoder's
        // AAC priming edit with that of the generated AAC packets.
        long movieClock = clock(generated.need("mvhd"));
        Box newEd = newTr.one("edts");
        long mediaStart = 0;
        if (newEd != null) {
            Box el = newEd.need("elst");
            int stride = version(el) == 1 ? 20 : 12;
            if (rows(el, stride) != 1)
                throw bad("系统音频编码器返回复杂时序。");
            mediaStart = stride == 20 ? i64(el.data, 16) : (int) u32(el.data, 12);
            if (mediaStart < 0 || u32(el.data, 8 + stride - 4) != 65536)
                throw bad("系统音轨的起点无效。");
        }
        Box ed = tr.one("edts");
        long empty = 0;
        if (ed != null) {
            Box el = ed.need("elst");
            int stride = version(el) == 1 ? 20 : 12;
            if (rows(el, stride) == 2)
                empty = ticks(el, 8);
        }
        if (targetTicks <= empty)
            throw bad("音轨时长太短。");
        long required = targetTicks - empty;
        long actual = convert(ticks(newTr.need("tkhd"), tkDuration(newTr.need("tkhd"))), movieClock, outScale);
        if (Math.abs(actual - required) > Math.max(outScale / 8, convert(3072, mediaScale, outScale)))
            throw bad("系统音轨时长与倍速不符。");
        int entries = empty > 0 ? 2 : 1;
        ByteBuffer el = ByteBuffer.allocate(8 + 20 * entries);
        el.putInt(1 << 24).putInt(entries);
        if (empty > 0)
            el.putLong(empty).putLong(-1).putInt(65536);
        el.putLong(required).putLong(mediaStart).putInt(65536);
        Box newEl = new Box("elst", el.array());
        if (ed == null) {
            ed = new Box("edts", new byte[0]);
            tr.items().add(tr.items().indexOf(tr.need("tkhd")) + 1, ed);
            ed.items().add(newEl);
        } else
            replaceChild(ed, newEl);
    }
    void retime(Rate rate, List<File> newAudio, BooleanSupplier stopped) throws IOException {
        if (rate.identity())
            return;
        Box movie = moov.need("mvhd");
        Timebase mv = new Timebase(clock(movie), rate);
        put32(movie.data, clockOffset(movie), mv.scale);
        setTicks(movie, clockOffset(movie) + 4, Math.multiplyExact(ticks(movie, clockOffset(movie) + 4), mv.mult));
        if(newAudio.size()!=audio.size())throw bad("变速音轨数量不符。");
        List<long[]> ranges=new ArrayList<>();
        long originalSize=file.length(),origin=originalSize;
        for (Box tr : tracks) {
            stop(stopped);
            Box tk = tr.need("tkhd");
            long duration = Math.multiplyExact(ticks(tk, tkDuration(tk)), mv.mult);
            setTicks(tk, tkDuration(tk), duration);
            if (audio.contains(tr)) {
                File source=newAudio.get(ranges.size());
                Box generated=childAudio(source);
                long[] range=audioData(source);
                ranges.add(range);
                origin=Math.addExact(origin,16);
                editList(tr, mv.mult, 1);
                replaceAudio(tr, generated, origin, range, mv.scale, duration);
                origin=Math.addExact(origin,range[1]);
                continue;
            }
            Box md = tr.need("mdia").need("mdhd");
            Timebase media = new Timebase(clock(md), rate);
            put32(md.data, clockOffset(md), media.scale);
            setTicks(md, clockOffset(md) + 4, Math.multiplyExact(ticks(md, clockOffset(md) + 4), media.mult));
            Box st = table(tr);
            timeTable(st.need("stts"), media.mult, false);
            timeTable(st.one("ctts"), media.mult, true);
            if (st.one("cslg") != null)
                throw bad("不支持此轨的额外合成时序表。");
            editList(tr, mv.mult, media.mult);
        }
        Box udta = moov.one("udta");
        if (udta != null) {
            Box ch = udta.one("chpl");
            if (ch != null) {
                int pos = version(ch) == 1 ? 8 : 4;
                check(ch.data, pos, 1);
                int n = ch.data[pos++] & 255;
                for (int i = 0; i < n; i++) {
                    long t = i64(ch.data, pos);
                    if (t < 0)
                        throw bad("章节起点无效。");
                    put64(ch.data, pos, rate.scaled(t));
                    pos += 8;
                    check(ch.data, pos, 1);
                    int bytes = ch.data[pos++] & 255;
                    check(ch.data, pos, bytes);
                    pos += bytes;
                }
            }
        }
        try (RandomAccessFile out = new RandomAccessFile(file, "rw")) {
            out.seek(moovOffset + 4);
            out.writeBytes("free");
            out.seek(originalSize);
            for(int i=0;i<ranges.size();i++){
                long[] range=ranges.get(i);
                out.writeInt(1);
                out.writeBytes("mdat");
                out.writeLong(Math.addExact(16, range[1]));
                try (RandomAccessFile in = new RandomAccessFile(newAudio.get(i), "r")) {
                    in.seek(range[0]);
                    byte[] buf = new byte[262144];
                    for (long left = range[1]; left > 0;) {
                        stop(stopped);
                        int n = (int) Math.min(buf.length, left);
                        in.readFully(buf, 0, n);
                        out.write(buf, 0, n);
                        left -= n;
                    }
                }
            }
            moov.write(out);
            // Re-read the movie index from disk. Media sample offsets still point to the
            // original video/sound/subtitle payloads, or to the appended replacement AAC.
            long indexAt = out.getFilePointer() - moov.length();
            out.seek(indexAt);
            java.security.MessageDigest digest;
            try {
                digest = java.security.MessageDigest.getInstance("SHA-256");
            } catch (java.security.NoSuchAlgorithmException e) {
                throw new AssertionError(e);
            }
            try (java.security.DigestOutputStream sink = new java.security.DigestOutputStream(new OutputStream() {
                public void write(int ignored) {}
                public void write(byte[] b, int off, int len) {}
            }, digest)) {
                moov.write(new DataOutputStream(sink));
            }
            byte[] expected = digest.digest(), chunk = new byte[65536];
            for (long left = out.length() - indexAt; left > 0;) {
                stop(stopped);
                int n = (int) Math.min(left, chunk.length);
                out.readFully(chunk, 0, n);
                digest.update(chunk, 0, n);
                left -= n;
            }
            if (!Arrays.equals(expected, digest.digest()))
                throw bad("变速容器索引写入校验失败。");
        }
    }
}
