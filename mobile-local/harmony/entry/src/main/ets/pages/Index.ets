import { common, bundleManager } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { fileIo as fs, picker } from '@kit.CoreFileKit';
import { media } from '@kit.MediaKit';
import { deviceInfo } from '@kit.BasicServicesKit';
import { report, mediaTask, mediaProgress, stopMedia, ScanResult } from 'libfscodecs.so';

async function inspect(file: fs.File): Promise<media.AVMetadata> {
  const reader = await media.createAVMetadataExtractor();
  try {
    reader.fdSrc = {fd: file.fd, offset: 0, length: fs.statSync(file.fd).size};
    return await reader.fetchMetadata();
  } finally { await reader.release(); }
}

function checkOriginal(fd: number, source: fs.Stat): void {
  const now = fs.statSync(fd);
  if (now.size !== source.size || now.ino !== source.ino || now.mtime !== source.mtime ||
    now.ctime !== source.ctime) {
    throw new Error('处理期间原片发生变化');
  }
  if (deviceInfo.sdkApiVersion >= 15) {
    if (now.mtimeNs !== source.mtimeNs) { throw new Error('处理期间原片发生变化'); }
  }
}

@Entry
@Component
struct Index {
  @State source: string = '';
  @State label: string = '尚未选择';
  @State capText: string = '8';
  @State message: string = '请选择本机视频';
  @State busy: boolean = false;
  @State allowConversion: boolean = false;
  @State preserveAac: boolean = true;
  @State displayMode: number = 0;
  @State sourceReport: string = '';
  @State cpuOnly: boolean = false;
  @State previews: boolean = false;
  @State installed: string = '';
  @State choosing: boolean = false;
  @State opening: boolean = false;
  @State updateMessage: string = '';
  private settings?: preferences.Preferences;
  @State codecReport: string = '';
  @State percent: number = 0;
  private running?: media.AVTranscoder;
  private stopRequested: boolean = false;
  private finishWait?: () => void;

  private context(): common.UIAbilityContext {
    return this.getUIContext().getHostContext() as common.UIAbilityContext;
  }
  aboutToAppear(): void {
    try {
      this.installed = bundleManager.getBundleInfoForSelfSync(bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT).versionName;
      const p = preferences.getPreferencesSync(this.context(), { name: 'FrameShrink' });
      this.settings = p;
      const cap = p.getSync('capMiB', '8');
      if (typeof cap === 'string' && Number.isSafeInteger(Math.floor(Number(cap) * 1048576)) &&
          Math.floor(Number(cap) * 1048576) > 0) { this.capText = cap; }
      this.cpuOnly = p.getSync('cpuOnly', false) === true;
      this.allowConversion = p.getSync('allowConversion', false) === true;
      this.preserveAac = p.getSync('preserveAac', true) === true;
      this.previews = p.getSync('previews', false) === true;
    } catch { this.updateMessage = '无法读取偏好设置，暂用默认值'; }
  }

  private async remember(): Promise<boolean> {
    try {
      const p = this.settings;
      if (!p) { throw new Error(); }
      const bytes = Math.floor(Number(this.capText) * 1048576);
      if (Number.isSafeInteger(bytes) && bytes > 0) { p.putSync('capMiB', this.capText); }
      p.putSync('cpuOnly', this.cpuOnly);
      p.putSync('allowConversion', this.allowConversion);
      p.putSync('preserveAac', this.preserveAac);
      p.putSync('previews', this.previews);
      await p.flush();
      return true;
    } catch {
      this.updateMessage = '保存偏好设置失败，请检查本机存储空间';
      return false;
    }
  }

  private async updates(): Promise<void> {
    if (this.busy || this.opening || this.choosing) { return; }
    this.opening = true;
    const url = 'https://github.com/BCSDL/FrameShrink/releases' + (this.previews ? '' : '/latest');
    try {
      if (!(await this.remember()) || this.busy || this.choosing) { return; }
      this.updateMessage = '';
      await this.context().openLink(url, { appLinkingOnly: false });
    } catch { this.updateMessage = '无法打开浏览器，请访问 ' + url; }
    finally { this.opening = false; }
  }

  private showCodecs(): void {
    if (this.codecReport) { this.codecReport = ''; return; }
    if (!canIUse('SystemCapability.Multimedia.Media.CodecBase')) {
      this.codecReport = '系统未提供编解码能力查询';
      return;
    }
    try { this.codecReport = report() || '未收到编解码能力报告'; }
    catch { this.codecReport = '无法查询编解码能力'; }
  }
  private openCpuEditor(): void {
    const cap = Number(this.capText);
    if (!Number.isFinite(cap) || cap < 0.001 || cap > 96) {
      this.message = '本地编辑器大小上限为 0.001 至 96 MiB';
      return;
    }
    this.getUIContext().getRouter().pushUrl({url: 'pages/Editor', params: {cap: cap}});
  }
  private async choose(): Promise<void> {
    if (this.opening || this.choosing || this.busy) { return; }
    this.choosing = true;
    try {
      const docs = new picker.DocumentViewPicker(this.context());
      const paths = await docs.select({maxSelectNumber:1, fileSuffixFilters:['MP4 视频|.mp4']});
      if (paths.length > 0) {
        this.source = paths[0];
        this.sourceReport = '';
        this.label = decodeURIComponent(paths[0].split('/').pop() || '已选视频');
        this.message = '所选视频只在本机处理';
      }
    } catch (e) { this.message = '未选取文件'; }
    finally { this.choosing = false; }
  }
  private async nativeStep(source: number, video: number, dest: number, mode: number): Promise<ScanResult> {
    if (this.stopRequested) { throw new Error('已取消'); }
    if (mode !== 7 && !canIUse('SystemCapability.Multimedia.Media.Spliter')) {
      throw new Error('此设备未提供原生媒体解封装服务');
    }
    if (mode === 6 && !canIUse('SystemCapability.Multimedia.Media.Muxer')) {
      throw new Error('此设备无法回封原始音轨');
    }
    if (mode === 0 && !canIUse('SystemCapability.Multimedia.Media.CodecBase')) {
      throw new Error('此设备无法按原片查询编解码能力');
    }
    this.percent = 0;
    const timer = setInterval(() => { this.percent = mediaProgress(); }, 300);
    try {
      const value = await mediaTask(source, video, dest, mode);
      if (this.stopRequested) { throw new Error('已取消'); }
      this.percent = 100;
      return value;
    } finally { clearInterval(timer); }
  }
  private async inspectSource(): Promise<void> {
    if (this.busy || this.choosing || this.opening || !this.source) { return; }
    this.busy = true;
    this.stopRequested = false;
    this.sourceReport = '';
    try {
      const file = fs.openSync(this.source, fs.OpenMode.READ_ONLY);
      try { this.sourceReport = (await this.nativeStep(file.fd, -1, -1, 0)).description; }
      finally { fs.closeSync(file); }
      this.message = '按原片的编码、分辨率与帧率或声道与采样率查询。实际色深和编码档次仍需设备支持。';
    } catch (e) { this.message = (e as Error).message || '读取原片规格失败'; }
    finally { this.busy = false; }
  }
  private async restoreAudio(input: fs.File, encoded: string, restored: string): Promise<void> {
    this.message = '回封原 AAC 音轨 · 逐包核对画面和音频';
    const file = fs.openSync(encoded, fs.OpenMode.READ_ONLY);
    try {
      const out = fs.openSync(restored, fs.OpenMode.CREATE | fs.OpenMode.READ_WRITE | fs.OpenMode.TRUNC);
      try { await this.nativeStep(input.fd, file.fd, out.fd, 6); }
      finally { fs.closeSync(out); }
    } finally { fs.closeSync(file); }
  }
  private async encode(input: fs.File, path: string, videoRate: number, audioRate: number): Promise<void> {
    const output = fs.openSync(path, fs.OpenMode.CREATE | fs.OpenMode.READ_WRITE | fs.OpenMode.TRUNC);
    try {
      const worker = await media.createAVTranscoder();
      this.running = worker;
      try {
        worker.fdSrc = {fd: input.fd, offset: 0, length: fs.statSync(input.fd).size};
        worker.fdDst = output.fd;
        let errText = '';
        let resolveEvent: () => void = () => {};
        const done = new Promise<void>((resolve) => { resolveEvent = resolve; });
        this.finishWait = resolveEvent;
        worker.on('complete', resolveEvent);
        worker.on('progressUpdate', (p: number) => { this.percent = p; });
        worker.on('error', (e: Error) => { errText = e.message; resolveEvent(); });
        const config: media.AVTranscoderConfig = {fileFormat:media.ContainerFormatType.CFT_MPEG_4,
          videoCodec:media.CodecMimeType.VIDEO_AVC, videoBitrate:videoRate, audioBitrate:audioRate};
        await worker.prepare(config);
        if (this.stopRequested) { throw new Error('已取消'); }
        await worker.start();
        await done;
        if (this.stopRequested || errText) { throw new Error(errText || '已取消'); }
      } finally {
        this.finishWait = undefined;
        this.running = undefined;
        await worker.release();
      }
    } finally { fs.closeSync(output); }
  }
  private async cancelJob(): Promise<void> {
    this.stopRequested = true;
    stopMedia();
    try { await this.running?.cancel(); } catch {}
    this.finishWait?.();
  }
  aboutToDisappear(): void { if (this.busy) { this.cancelJob(); } }

  private async run(): Promise<void> {
    if (this.opening || this.choosing || this.busy) { return; }
    const cap = Math.floor(Number(this.capText) * 1048576);
    if (!this.displayMode && !(cap > 0 && Number.isSafeInteger(cap))) { this.message = '请输入有效的 MiB 大小'; return; }
    this.busy = true;
    this.stopRequested = false;
    this.percent = 0;
    let input: fs.File | undefined;
    const temp = this.context().cacheDir + '/export-' + Date.now() + '.mp4';
    const restored = temp + '.audio.mp4';
    try {
      input = fs.openSync(this.source, fs.OpenMode.READ_ONLY);
      const initial = fs.statSync(input.fd);
      const originalSize = initial.size;
      if (!Number.isSafeInteger(originalSize) || originalSize <= 0) { throw new Error('原文件大小无效'); }
      let size = originalSize;
      let result = this.source;
      if (this.displayMode) {
        this.message = '修改显示矩阵并逐字节复核';
        const out = fs.openSync(temp, fs.OpenMode.CREATE | fs.OpenMode.READ_WRITE | fs.OpenMode.TRUNC);
        try {
          await this.nativeStep(input.fd, -1, out.fd, this.displayMode);
        } finally { fs.closeSync(out); }
        result = temp;
      } else if (size >= cap) {
        if (!this.allowConversion) { throw new Error('原片超过上限。启用兼容导出，或在桌面版保留原音轨和媒体规格。'); }
        if (!canIUse('SystemCapability.Multimedia.Media.AVTranscoder')) {
          throw new Error('此设备未提供系统视频转码能力');
        }
        const info = await inspect(input);
        const seconds = Number(info.duration) / 1000;
        const tracks = Number(info.trackCount);
        if (!Number.isFinite(seconds) || !(seconds > 0) || !Number(info.videoWidth) ||
          (tracks !== 1 && tracks !== 2)) {
          throw new Error('兼容导出仅支持普通单视频、最多一条音轨的素材');
        }
        const keep = this.preserveAac && tracks === 2;
        let audioBudget = 0;
        if (this.preserveAac) {
          this.message = '统计原音轨占用空间';
          audioBudget = (await this.nativeStep(input.fd, -1, -1, 8)).audioBytes;
          if (keep !== (audioBudget > 0)) { throw new Error('无法确认原音轨数量'); }
          if (audioBudget >= cap) { throw new Error('原音轨已占满上限，请提高目标大小'); }
          if (keep && !canIUse('SystemCapability.Multimedia.Media.Muxer')) {
            throw new Error('此设备无法回封原始音轨');
          }
        }
        const audio = Math.min(128000, Math.floor(cap * 8 / seconds * 0.15));
        let rate = Math.floor((cap * .975 - 2048 - audioBudget) * 8 / seconds -
          (keep || tracks === 1 ? 0 : audio));
        result = keep ? restored : temp;
        for (let attempt=1; attempt <= 3; attempt++) {
          if (rate < 8000 || audio < 1000) { throw new Error('目标太小'); }
          if (this.stopRequested) { throw new Error('已取消'); }
          this.message = '系统转码 · 第 ' + attempt + ' 轮';
          await this.encode(input, temp, rate, audio);
          if (keep) { await this.restoreAudio(input, temp, restored); }
          size = fs.statSync(result).size;
          if (size > 0 && size < cap) { break; }
          rate = Math.floor(rate * Math.min(.96, (cap - audioBudget) / Math.max(1, size - audioBudget) * .97));
        }
        if (!(size > 0 && size < cap)) { throw new Error('实测成品超限，请提高上限'); }
        const checked = fs.openSync(result, fs.OpenMode.READ_ONLY);
        try {
          const out = await inspect(checked);
          if (out.videoWidth !== info.videoWidth || out.videoHeight !== info.videoHeight ||
              out.trackCount !== info.trackCount || !(Math.abs(Number(out.duration) - Number(info.duration)) <= 120)) {
            throw new Error('成品尺寸、轨道数或时长校验失败');
          }
        } finally { fs.closeSync(checked); }
      }
      if (this.stopRequested) { throw new Error('已取消'); }
      checkOriginal(input.fd, initial);
      this.message = '成品 ' + size + ' 字节，请选择新文件';
      const docs = new picker.DocumentViewPicker(this.context());
      const target = await docs.save({newFileNames:['FrameShrink-' + Date.now() + '.mp4']});
      if (!target.length || this.stopRequested) { throw new Error('未保存'); }
      if (target[0] === this.source) { throw new Error('请为成品新建文件'); }
      const dest = fs.openSync(target[0], fs.OpenMode.READ_WRITE);
      try {
        if (fs.statSync(dest.fd).size !== 0) { throw new Error('请选择新的空文件'); }
        try {
          const src = fs.openSync(result, fs.OpenMode.READ_ONLY);
          try {
            if (result === this.source) { checkOriginal(src.fd, initial); }
            await fs.copyFile(src.fd, dest.fd);
            fs.fsyncSync(dest.fd);
            if (this.stopRequested || fs.statSync(dest.fd).size !== size) { throw new Error('保存未完成'); }
            this.message = '逐字节核对保存结果';
            await this.nativeStep(src.fd, -1, dest.fd, 7);
            checkOriginal(input.fd, initial);
          } finally { fs.closeSync(src); }
        } catch (e) {
          fs.truncateSync(dest.fd, 0);
          throw new Error((e as Error).message);
        }
      } finally { fs.closeSync(dest); }
      this.message = '已保存 · ' + size + ' 字节';
    } catch (e) { this.message = this.stopRequested ? '已取消' : ((e as Error).message || '未完成导出'); }
    finally {
      if (input) { fs.closeSync(input); }
      try { fs.unlinkSync(temp); } catch {}
      try { fs.unlinkSync(restored); } catch {}
      this.busy = false;
    }
  }
  build() {
    Scroll() {
      Column({space:16}) {
        Text('帧度 · 本机导出 ' + this.installed).fontSize(28).fontWeight(FontWeight.Bold)
        Button('本地编辑器 · 合并、变速、旋转与拆分').enabled(!this.busy && !this.opening && !this.choosing).onClick(() => {
          this.getUIContext().getRouter().pushUrl({url: 'pages/Editor'});
        })
        Row({space:8}) {
          Checkbox().select(this.cpuOnly).enabled(!this.busy && !this.opening && !this.choosing).onChange((yes:boolean) => {
            this.cpuOnly = yes;
            this.remember();
            this.message = yes ? '请进入本地编辑器选择短片' : (this.source ? '所选视频只在本机处理' : '请选择本机视频');
          })
          Text('仅 CPU · 软件解码和编码').layoutWeight(1)
        }
        if (!this.cpuOnly) {
          Button('选择 MP4 原片').enabled(!this.busy && !this.opening && !this.choosing).onClick(() => { this.choose(); })
          Text(this.label).fontSize(15)
          if (this.source) {
            Button('查看原片各轨道的设备支持').enabled(!this.busy && !this.opening && !this.choosing)
              .onClick(() => { this.inspectSource(); })
            if (this.sourceReport) { Text(this.sourceReport).fontSize(14).width('100%') }
          }
          Select([{value:'指定大小'}, {value:'顺时针 90°'}, {value:'旋转 180°'}, {value:'逆时针 90°'},
            {value:'水平镜像'}, {value:'垂直镜像'}])
            .selected(this.displayMode).value(['指定大小', '顺时针 90°', '旋转 180°', '逆时针 90°',
              '水平镜像', '垂直镜像'][this.displayMode])
            .enabled(!this.busy && !this.opening && !this.choosing)
            .onSelect((index: number) => { this.displayMode = index; })
        }
        if (this.cpuOnly || !this.displayMode) {
          Text('最终大小上限（MiB）')
          TextInput({text:this.capText}).type(InputType.NUMBER_DECIMAL).enabled(!this.busy && !this.opening && !this.choosing)
            .onChange((s:string) => { this.capText = s; this.remember(); })
        }
        if (this.cpuOnly) {
          Text('系统转码器无法指定仅 CPU。将使用内置离线编辑器并带入上限，请在编辑器里选片。支持 96 MiB、10 分钟、1080p 以内的 H.264 8 位 SDR 短片。').fontSize(14)
          Button('进入 CPU 编辑器选片').enabled(!this.opening && !this.choosing && !this.busy).onClick(() => { this.openCpuEditor(); })
        } else if (this.displayMode) {
          Text('原生大文件处理。仅修改普通 MP4 的显示矩阵，保留音视频、HDR 和时间戳。部分播放器会忽略方向。需要原片大小的临时空间。').fontSize(14)
          Button('保存方向副本').enabled(!this.busy && !this.opening && !this.choosing && this.source.length > 0)
            .onClick(() => { this.run(); })
        } else {
          Row({space:8}) {
            Checkbox().select(this.allowConversion).enabled(!this.busy && !this.opening && !this.choosing).onChange((yes:boolean) => { this.allowConversion = yes; this.remember(); })
            Text('允许系统兼容导出（H.264／AAC）').layoutWeight(1)
          }
          if (this.allowConversion) {
            Row({space:8}) {
              Checkbox().select(this.preserveAac).enabled(!this.busy && !this.opening && !this.choosing)
                .onChange((yes:boolean) => { this.preserveAac = yes; this.remember(); })
              Text('保留原 AAC 音轨，无法原样回封则停止').layoutWeight(1)
            }
          }
          Text('原片已达标时逐字节复制。兼容导出会重编码画面，HDR、色彩及其他标签可能变化。保留音频时从原片回封并逐包校验。取消勾选会重编音频。').fontSize(14)
          Button('开始处理').enabled(!this.busy && !this.opening && !this.choosing && this.source.length > 0).onClick(() => { this.run(); })
        }
        if (this.busy) {
          Progress({value:this.percent,total:100,type:ProgressType.Linear}).width('100%')
          Button('取消').onClick(() => { this.cancelJob(); })
        }
        Text(this.message)
        Button(this.codecReport ? '收起设备能力' : '查询视频和音频编解码能力')
          .onClick(() => { this.showCodecs(); })
        if (this.codecReport) {
          Text(this.codecReport).fontSize(14).lineHeight(24).width('100%')
          Text('此表显示系统报告的可用实现。实际使用的编码器、色深和声道支持取决于导出方式和原片。').fontSize(13)
        }
        Divider()
        Row({space:8}) {
          Checkbox().select(this.previews).enabled(!this.busy && !this.opening && !this.choosing)
            .onChange((yes:boolean) => { this.previews = yes; this.remember(); })
          Text('包括预发布版').layoutWeight(1)
        }
        Button(this.previews ? '查看全部发布版本' : '查看最新正式版')
          .enabled(!this.busy && !this.opening && !this.choosing).onClick(() => { this.updates(); })
        Text(this.busy ? '处理和保存完成后可查看更新' :
          '仅打开 GitHub 发布页，不会自动安装。鸿蒙 HAP 需由原签名方签名并覆盖安装，请勿卸载旧版。')
          .fontSize(13)
        if (this.updateMessage) { Text(this.updateMessage).fontSize(13).copyOption(CopyOptions.LocalDevice) }
      }.width('100%').padding(24)
    }.width('100%').height('100%')
  }
}
