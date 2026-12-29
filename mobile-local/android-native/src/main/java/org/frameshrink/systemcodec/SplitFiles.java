package org.frameshrink.systemcodec;

import android.content.ContentResolver;
import android.net.Uri;
import android.provider.DocumentsContract;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Locale;
import java.util.UUID;
import java.util.function.BooleanSupplier;
import java.util.function.IntConsumer;

/** A private result set. Only release one complete, read-back verified directory to SAF. */
final class SplitFiles {
    final File folder;
    final String extension;
    private File[] parts;
    static long durationUs(String value) {
        long us = new BigDecimal(value.trim()).multiply(BigDecimal.valueOf(1_000_000))
                .setScale(0,RoundingMode.DOWN).longValueExact();
        if (us <= 0) throw new IllegalArgumentException("每段时长必须大于零。");
        return us;
    }
    static String extension(String name) throws IOException {
        String ext = name.substring(name.lastIndexOf('.')+1).toLowerCase(Locale.ROOT);
        if (!ext.matches("mkv|mp4|m4v|mov|webm")) throw new IOException("支持 MKV、MP4、MOV、M4V 或 WebM。");
        return ext;
    }
    static String mime(String ext) {
        switch (ext) {
            case "mkv": return "video/x-matroska";
            case "mov": return "video/quicktime";
            case "webm": return "video/webm";
            case "m4v": return "video/x-m4v";
            default: return "video/mp4";
        }
    }
    SplitFiles(File cache,String extension) throws IOException {
        this.extension=extension;
        folder=Files.createTempDirectory(cache.toPath(),"fs-parts-").toFile();
    }
    SplitFiles(PendingExport record) throws IOException {
        if(record.count<=0)throw new IOException("无可保存分段。");
        folder=record.media;
        extension=record.ext;
        parts=new File[record.count];
        for(int i=0;i<parts.length;i++)
            parts[i]=new File(folder,String.format(Locale.ROOT,"part-%05d.%s",i+1,extension));
    }
    int create(File source,File checkpoint,long bytes,long us,BooleanSupplier stopped,IntConsumer progress) throws IOException {
        if (bytes >= source.length()) throw new IOException("每段大小上限必须小于原片大小。");
        if (bytes < 0 || us < 0 || (bytes == 0 && us == 0)) throw new IOException("请输入每段大小或时长。");
        parts=NativeSplit.split(source,folder,checkpoint,bytes,us,stopped,progress);
        if (parts == null || parts.length == 0) throw new IOException("没有可交付的分段。");
        for (File part:parts) {
            if (stopped.getAsBoolean()) throw new IOException("已取消。");
            if (!folder.equals(part.getParentFile()) || !part.isFile() || part.length() == 0 ||
                    (bytes > 0 && part.length() >= bytes)) throw new IOException("分段文件或实际大小不符合要求。");
        }
        return parts.length;
    }
    void clear() {
        File[] files=folder.listFiles();
        if (files!=null) for(File file:files) file.delete();
        folder.delete();
    }

    private static byte[] transfer(InputStream input,OutputStream output) throws Exception {
        if (input==null) throw new IOException("无法校验目标中的分段。");
        MessageDigest digest=MessageDigest.getInstance("SHA-256");
        byte[] buf=new byte[256*1024];
        int n;
        while((n=input.read(buf))!=-1) {
            if(output!=null)output.write(buf,0,n);
            digest.update(buf,0,n);
        }
        return digest.digest();
    }
    String save(ContentResolver resolver,Uri tree,String filename,IntConsumer count) throws Exception {
        Uri parent=DocumentsContract.buildDocumentUriUsingTree(tree,DocumentsContract.getTreeDocumentId(tree));
        String suffix=UUID.randomUUID().toString().substring(0,10);
        String stem=filename.substring(0,Math.min(50,Math.max(0,filename.lastIndexOf('.'))));
        if (stem.trim().isEmpty()) stem="FrameShrink";
        String target=stem+"_parts_"+suffix;
        Uri dir=DocumentsContract.createDocument(resolver,parent,DocumentsContract.Document.MIME_TYPE_DIR,
                "FrameShrink-"+suffix+".part");
        if (dir==null) throw new IOException("无法创建分段目录。");
        ArrayList<Uri> created=new ArrayList<>();
        boolean saved=false;
        try {
            for(int i=0; i<parts.length; i++) {
                String name=String.format(Locale.ROOT,"part-%05d.%s",i+1,extension);
                Uri child=DocumentsContract.createDocument(resolver,dir,mime(extension),name);
                if (child==null) throw new IOException("无法创建分段文件。");
                created.add(child);
                byte[] expected;
                try(InputStream in=new FileInputStream(parts[i]); OutputStream out=resolver.openOutputStream(child,"wt")){
                    if(out==null)throw new IOException("成品目录不可写。");
                    expected=transfer(in,out);
                }
                try(InputStream in=resolver.openInputStream(child)){
                    if(!Arrays.equals(expected,transfer(in,null)))throw new IOException("第 "+(i+1)+" 段回读校验失败。");
                }
                count.accept(i+1);
            }
            if (DocumentsContract.renameDocument(resolver,dir,target)==null)
                throw new IOException("目标不支持提交分段目录，请改用本地存储。");
            saved=true;
            return target;
        } finally {
            if (!saved) {
                for (Uri document:created) try { DocumentsContract.deleteDocument(resolver,document); } catch(Exception ignored) {}
                try { DocumentsContract.deleteDocument(resolver,dir); } catch(Exception ignored) {}
            }
        }
    }
}
