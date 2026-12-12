// On the public site the service worker obtains the runtime directly from its distributor.
if (!navigator.serviceWorker?.controller) {
  const form = document.querySelector("form");
  const message = document.querySelector("#offline");
  const unblock = () => { if (form) form.inert = false; };
  if (form) form.inert = true;
  message.textContent = "首次打开需下载约 31 MiB 本地编辑引擎";
  if (!navigator.serviceWorker) message.textContent = "请使用支持离线缓存的手机浏览器打开";
  else {
    navigator.serviceWorker.addEventListener("controllerchange", unblock, {once:true});
    navigator.serviceWorker.register("./sw.js").then(registration => {
      const worker = registration.installing;
      if (worker) worker.addEventListener("statechange", () => {
        if (worker.state === "redundant" && !navigator.serviceWorker.controller)
          message.textContent = "引擎下载或校验失败，请检查网络后刷新重试";
      });
      if (navigator.serviceWorker.controller) unblock();
    }).catch(() => { message.textContent = "浏览器未能安装本地引擎，请检查离线存储权限后刷新"; });
  }
}
