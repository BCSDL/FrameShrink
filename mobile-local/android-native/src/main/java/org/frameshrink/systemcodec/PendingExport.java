package org.frameshrink.systemcodec;

import java.io.*;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.UUID;
import java.util.function.BooleanSupplier;

/**
 * Verified files outlive the Activity and the process. Metadata is written and
 * synced before a same-volume atomic move makes the media visible to retries.
 * The only paths persisted in records are application-generated basenames.
 */
final class PendingExport {
    final File media;
    private final File receipt;
    final String name, sourceUri, watchKey, ext;
    final java.util.Set<String> sourceUris = new java.util.HashSet<>();
    final int count;
    final long bytes;
    private final byte[] expected;

    private PendingExport(File dir, String key) throws IOException {
        if(!key.matches("[a-f0-9-]{36}"))throw new IOException("无效的导出记录。");
        receipt=new File(dir,key+".ready");
        try(DataInputStream in=new DataInputStream(new BufferedInputStream(new FileInputStream(receipt)))){
            if(in.readInt()!=0x46535231)throw new IOException("无法读取待保存记录。");
            ext=in.readUTF();
            name=in.readUTF();
            sourceUri=in.readUTF();
            watchKey=in.readUTF();
            count=in.readInt();
            bytes=in.readLong();
            expected=new byte[32];
            in.readFully(expected);
            sourceUris.add(sourceUri);
            // 0.2.16 receipts end after the digest. Append additional protected
            // inputs so old installations can still read a new delivery.
            while(in.available()>0)sourceUris.add(in.readUTF());
        }
        if(!ext.matches("mp4|mkv|mov|m4v|webm") || !watchKey.matches("([a-f0-9]{64})?") ||
                count<0 || count>10000 || bytes<=0)throw new IOException("待保存记录不完整。");
        media=new File(dir,key+(count==0?"."+ext:".parts"));
    }

    static List<PendingExport> list(File dir) {
        ArrayList<PendingExport> all=new ArrayList<>();
        File[] records=dir.listFiles(f->f.getName().endsWith(".ready"));
        if(records!=null)for(File f:records){
            try{
                PendingExport entry=new PendingExport(dir,f.getName().substring(0,f.getName().length()-6));
                if(entry.media.exists())all.add(entry);
            }catch(IOException ignored){} // Never discard media on a transient storage error.
        }
        all.sort((a,b)->Long.compare(a.receipt.lastModified(),b.receipt.lastModified()));
        return all;
    }
    static PendingExport stage(File dir,File ready,String name,String uri,String watchKey,
                               String ext,int count,BooleanSupplier stopped) throws IOException {
        return stage(dir,ready,name,uri,watchKey,ext,count,stopped,java.util.Collections.emptySet());
    }
    static PendingExport stage(File dir,File ready,String name,String uri,String watchKey,
                               String ext,int count,BooleanSupplier stopped,
                               java.util.Set<String> inputs) throws IOException {
        if(!dir.isDirectory()&&!dir.mkdirs())throw new IOException("无法暂存成品。");
        String key=UUID.randomUUID().toString();
        File record=new File(dir,key+".ready");
        boolean moved=false;
        try {
            MessageDigest digest=sha();
            long bytes=inspect(ready,ext,count,digest,stopped);
            try(FileOutputStream file=new FileOutputStream(record);
                DataOutputStream out=new DataOutputStream(new BufferedOutputStream(file))){
                out.writeInt(0x46535231);out.writeUTF(ext);out.writeUTF(name);out.writeUTF(uri);
                out.writeUTF(watchKey);out.writeInt(count);out.writeLong(bytes);out.write(digest.digest());
                for(String input:inputs)if(!input.equals(uri))out.writeUTF(input);
                out.flush();file.getFD().sync();
            }
            PendingExport entry=new PendingExport(dir,key);
            if(stopped.getAsBoolean())throw new IOException("已取消。");
            Files.move(ready.toPath(),entry.media.toPath(),StandardCopyOption.ATOMIC_MOVE);
            moved=true;
            return entry;
        }finally{
            if(!moved)record.delete();
        }
    }
    static byte[] digest(InputStream in,BooleanSupplier stop)throws IOException{
        MessageDigest hash=sha();
        byte[] chunk=new byte[256*1024];
        for(int n;(n=in.read(chunk))!=-1;){
            if(stop.getAsBoolean())throw new IOException("已取消。");
            hash.update(chunk,0,n);
        }
        return hash.digest();
    }
    static MessageDigest sha(){
        try{return MessageDigest.getInstance("SHA-256");}
        catch(java.security.NoSuchAlgorithmException impossible){throw new AssertionError(impossible);}
    }
    private static long inspect(File ready,String ext,int count,MessageDigest digest,BooleanSupplier stopped)throws IOException{
        if(count>0) {
            String[] names=ready.list();
            if(names==null||names.length!=count)throw new IOException("分段数目与暂存记录不符。");
        }
        long total=0;
        byte[] buffer=new byte[256*1024];
        for(int i=1;i<=Math.max(1,count);i++) {
            File file=count==0?ready:new File(ready,String.format(Locale.ROOT,"part-%05d.%s",i,ext));
            long len=file.length();
            if(len<=0||!Files.isRegularFile(file.toPath(),LinkOption.NOFOLLOW_LINKS))
                throw new IOException("暂存成品文件缺失。");
            if(count>0)digest.update(java.nio.ByteBuffer.allocate(8).putLong(len).array());
            try(InputStream in=new FileInputStream(file)){
                int n;
                while((n=in.read(buffer))!=-1){
                    if(stopped.getAsBoolean())throw new IOException("已取消。");
                    digest.update(buffer,0,n);total+=n;
                }
            }
        }
        return total;
    }
    void check()throws IOException{
        MessageDigest digest=sha();
        if(inspect(media,ext,count,digest,()->false)!=bytes || !Arrays.equals(expected,digest.digest()))
            throw new IOException("待保存文件内容改变，无法交付。");
    }
    String hex(){return hex(expected);}
    static String hex(byte[] expected){
        StringBuilder s=new StringBuilder(64);
        for(byte v:expected)s.append(Character.forDigit((v>>>4)&15,16)).append(Character.forDigit(v&15,16));
        return s.toString();
    }
    boolean matches(byte[] digest){return Arrays.equals(expected,digest);}

    /** Only after a verified save or explicit user discard. */
    void remove()throws IOException{
        if(count>0){
            for(int i=1;i<=count;i++)
                Files.deleteIfExists(new File(media,String.format(Locale.ROOT,"part-%05d.%s",i,ext)).toPath());
        }
        Files.deleteIfExists(media.toPath());
        Files.deleteIfExists(receipt.toPath());
    }
}
