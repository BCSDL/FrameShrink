import { webview } from '@kit.ArkWeb';
import { common } from '@kit.AbilityKit';
import { fileIo as fs, picker } from '@kit.CoreFileKit';
import { util } from '@kit.ArkTS';

const origin = 'https://frameshrink.invalid/';
const page = origin + 'index.html';
const maxOutput = 128 * 1024 * 1024;
const chunkSize = 64 * 1024;
interface EditorOptions {
  cap?: number;
}

function mime(path: string): string {
  if (path.endsWith('.html')) return 'text/html';
  if (path.endsWith('.js')) return 'text/javascript';
  if (path.endsWith('.css')) return 'text/css';
  if (path.endsWith('.wasm')) return 'application/wasm';
  if (path.endsWith('.png')) return 'image/png';
  if (path.endsWith('.webmanifest')) return 'application/manifest+json';
  return 'text/plain';
}

class ExportBridge {
  chooseOutput: (name: string, mime: string, size: number) => void;
  acceptChunk: (offset: number, encoded: string) => void;
  constructor(choose: (name: string, mime: string, size: number) => void,
              chunk: (offset: number, encoded: string) => void) {
    this.chooseOutput = choose;
    this.acceptChunk = chunk;
  }
}

@Entry
@Component
struct Editor {
  private controller: webview.WebviewController = new webview.WebviewController();
  private scheme: webview.WebSchemeHandler = new webview.WebSchemeHandler();
  private bridge: ExportBridge = new ExportBridge((name, type, size) => { this.save(name, size); },
    (offset, text) => { this.accept(offset, text); });
  private destination?: fs.File;
  private sourceUris: Set<string> = new Set<string>();
  private choosing: boolean = false;
  private active: boolean = true;
  private writtenBytes: number = 0;
  private totalBytes: number = 0;
  @State message: string = '';

  private context(): common.UIAbilityContext {
    return this.getUIContext().getHostContext() as common.UIAbilityContext;
  }
  private attach(): void {
    const options = this.getUIContext().getRouter().getParams() as EditorOptions;
    const cap = options?.cap;
    const urlWithCap = typeof cap === 'number' && Number.isFinite(cap) && cap >= 0.001 && cap <= 96
      ? page + '#cap=' + String(cap) : page;
    this.scheme.onRequestStart((req, handler) => {
      const url = req.getRequestUrl();
      const path = (url === urlWithCap ? page : url).slice(origin.length);
      const allowed = url.startsWith(origin) && req.getRequestMethod() === 'GET' &&
        /^(?:(?:vendor|licenses)\/)?[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$/.test(path);
      const response = new webview.WebSchemeHandlerResponse();
      let data: Uint8Array = new Uint8Array(0);
      let ok = false;
      if (allowed) {
        try {
          data = this.context().resourceManager.getRawFileContentSync('editor/' + path);
          ok = true;
        } catch {}
      }
      response.setUrl(url);
      response.setStatus(ok ? 200 : 404);
      response.setStatusText(ok ? 'OK' : 'Not Found');
      response.setMimeType(mime(path));
      response.setHeaderByName('Content-Security-Policy', "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; connect-src 'self' blob:; object-src 'none'; frame-src 'none'; base-uri 'none'", true);
      handler.didReceiveResponse(response);
      if (ok) handler.didReceiveResponseBody(data.buffer as ArrayBuffer);
      handler.didFinish();
      return true;
    });
    this.controller.setWebSchemeHandler('https', this.scheme);
    this.controller.loadUrl(urlWithCap);
  }
  private async select(fileList: FileSelectorResult): Promise<void> {
    try {
      const docs = new picker.DocumentViewPicker(this.context());
      const uris = await docs.select({maxSelectNumber: 100});
      for (const uri of uris) { this.sourceUris.add(uri); }
      fileList.handleFileList(uris);
    } catch { fileList.handleFileList([]); }
  }
  private async save(name: string, size: number): Promise<void> {
    if (this.choosing || this.destination || !this.active) return;
    if (!Number.isSafeInteger(size) || size <= 0 || size > maxOutput) {
      this.message = '文件超过本地编辑器的保存上限'; return;
    }
    this.choosing = true;
    try {
      const docs = new picker.DocumentViewPicker(this.context());
      const uris = await docs.save({newFileNames: [name.replace(/[\\/:*?"<>|]/g, '_')]});
      if (!this.active || !uris.length) { this.message = '已取消保存'; return; }
      if (this.sourceUris.has(uris[0])) throw new Error('请为成品选择新文件');
      const output = fs.openSync(uris[0], fs.OpenMode.READ_WRITE);
      if (fs.statSync(output.fd).size !== 0) {
        fs.closeSync(output); throw new Error('请选择新建的空文件');
      }
      this.destination = output;
      this.writtenBytes = 0;
      this.totalBytes = size;
      this.message = '正在保存';
      this.next();
    } catch (err) { this.finish(false, (err as Error).message); }
    finally { this.choosing = false; }
  }
  private next(): void {
    const count = Math.min(this.totalBytes - this.writtenBytes, chunkSize);
    const pos = this.writtenBytes;
    const js = 'window.frameShrinkExportChunk(' + pos + ',' + count +
      ').then(s=>window.FrameShrinkFiles.acceptChunk(' + pos + ',s)).catch(()=>window.FrameShrinkFiles.acceptChunk(' + pos + ',""));void 0';
    this.controller.runJavaScript(js).catch(() => { this.finish(false, '读取成品失败'); });
  }
  private accept(pos: number, encoded: string): void {
    if (!this.destination) return;
    try {
      const count = Math.min(this.totalBytes - this.writtenBytes, chunkSize);
      if (this.writtenBytes !== pos || encoded.length !== 4 * Math.ceil(count / 3)) throw new Error('保存数据长度不符');
      const bytes = new util.Base64Helper().decodeSync(encoded);
      if (bytes.length !== count || fs.writeSync(this.destination.fd, bytes.buffer as ArrayBuffer) !== count)
        throw new Error('写入文件失败');
      this.writtenBytes += count;
      if (this.writtenBytes === this.totalBytes) {
        fs.fsyncSync(this.destination.fd);
        if (fs.statSync(this.destination.fd).size !== this.totalBytes) throw new Error('保存长度校验失败');
        this.finish(true, '已保存 · ' + this.totalBytes + ' 字节');
      } else { this.next(); }
    } catch (err) { this.finish(false, (err as Error).message); }
  }
  private finish(success: boolean, message: string): void {
    if (this.destination) {
      try {
        if (!success) fs.truncateSync(this.destination.fd, 0);
      } finally { fs.closeSync(this.destination); this.destination = undefined; }
    }
    this.message = message;
  }
  aboutToDisappear(): void {
    this.active = false;
    this.finish(false, '');
  }
  build() {
    Column() {
      Row() {
        Button('返回系统压缩').onClick(() => { this.getUIContext().getRouter().back(); })
        if (this.message) { Text(this.message).fontSize(13).layoutWeight(1).margin({left: 8}) }
      }.width('100%').padding(6)
      Web({src: 'about:blank', controller: this.controller})
        .javaScriptAccess(true).domStorageAccess(true).fileAccess(false)
        .javaScriptProxy({object: this.bridge, name: 'FrameShrinkFiles', methodList: ['chooseOutput', 'acceptChunk'], controller: this.controller})
        .onControllerAttached(() => { this.attach(); })
        .onShowFileSelector((event) => {
          if (!event) return false;
          this.select(event.result);
          return true;
        })
        .onLoadIntercept((event) => {
          if (!event) return true;
          const url = event.data.getRequestUrl();
          return url !== page && !/^https:\/\/frameshrink\.invalid\/index\.html#cap=[0-9.]+$/.test(url)
            && url !== 'about:blank' && !url.startsWith(origin + 'licenses/');
        })
        .layoutWeight(1).width('100%')
    }.width('100%').height('100%')
  }
}
