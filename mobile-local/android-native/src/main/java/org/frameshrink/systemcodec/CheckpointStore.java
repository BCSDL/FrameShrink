package org.frameshrink.systemcodec;

import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.MessageDigest;

/**
 * The scope is application-private. Source identities are computed as the
 * provider is read, not from a potentially reused document name or URI.
 * A process-wide single worker owns all writers, including after recreation.
 */
final class CheckpointStore {
    private final File base;
    private static File activeCache;
    CheckpointStore(File noBackup){base=new File(noBackup,"checkpoints");}

    File open(byte[] identity,String plan)throws IOException{
        MessageDigest sha=PendingExport.sha();
        sha.update(identity);
        sha.update(plan.getBytes(StandardCharsets.UTF_8));
        File result=new File(base,PendingExport.hex(sha.digest()));
        if(!result.isDirectory()&&!result.mkdirs())throw new IOException("无法创建断点目录。");
        if(Files.isSymbolicLink(result.toPath()))throw new IOException("断点目录无效。");
        return result;
    }

    void discard(File checkpoint)throws IOException{
        if(checkpoint==null)return;
        if(!base.equals(checkpoint.getParentFile())||!checkpoint.getName().matches("[0-9a-f]{64}"))
            throw new IOException("断点目录无效。");
        removeTree(checkpoint);
    }
    void clear()throws IOException{
        File[] jobs=base.listFiles(f->f.getName().matches("[0-9a-f]{64}"));
        if(jobs!=null)for(File job:jobs)discard(job);
    }

    // Keep crash leftovers inside one dedicated cache subdirectory per
    // process. Never touch the media already moved to deliveries/.
    static synchronized File cache(File root)throws IOException{
        if(activeCache!=null&&activeCache.isDirectory())return activeCache;
        File runs=new File(root,"export-runs");
        Files.createDirectories(runs.toPath());
        File[] stale=runs.listFiles(f->f.getName().matches("run-[0-9]+"));
        if(stale!=null)for(File f:stale)try{removeTree(f);}catch(IOException ignored){}
        activeCache=Files.createTempDirectory(runs.toPath(),"run-").toFile();
        return activeCache;
    }

    static void removeTree(File job)throws IOException{
        if(!Files.isSymbolicLink(job.toPath())){
            File[] files=job.listFiles();
            if(files!=null)for(File f:files)removeTree(f);
        }
        Files.deleteIfExists(job.toPath());
    }
}