namespace Jiying.Desktop;

public partial class PlatformConnectionWindow
{
    // Keep the official QR's expiry, refresh and verification handlers intact.
    internal const string XiaohongshuQrStyleScript = """
        (() => {
          if (!/(^|\.)xiaohongshu\.com$/.test(location.hostname)) return;
          const install = () => {
            if (!document.documentElement || document.getElementById('jiying-scan-style')) return;
            const style=document.createElement('style'); style.id='jiying-scan-style';
            style.textContent=`
              html,body {margin:0!important;overflow:hidden!important;background:#fff!important;}
              .main-container,.header-container,.reds-mask,.login-container>.close {display:none!important;}
              .login-modal {position:fixed!important;inset:0!important;background:#fff!important;}
              .login-container {position:fixed!important;inset:0!important;transform:none!important;
                width:100%!important;height:100%!important;border-radius:0!important;box-shadow:none!important;background:#fff!important;}
              .login-container>.container {height:100%!important;padding:0!important;
                display:flex!important;align-items:center!important;justify-content:center!important;background:#fff!important;}
              .login-container>.container>:not(.code-area),.course-video {display:none!important;}
              .login-container .code-area {margin:0!important;padding:16px!important;border:0!important;}
              .login-container .qrcode {width:232px!important;height:232px!important;padding:16px!important;}
              .login-container .qrcode-img {width:200px!important;height:200px!important;max-width:none!important;}
              .login-container .tip,.login-container .tip>* {color:#444!important;}
            `;
            (document.head||document.documentElement).appendChild(style);
          };
          install(); document.addEventListener('DOMContentLoaded',install,{once:true});
        })();
        """;
    internal const string XiaohongshuLoginStateScript = """
        (() => {
          const flag=window.__INITIAL_STATE__?.user?.loggedIn;
          const value=typeof flag==='boolean'?flag:flag?.value;
          const modal=document.querySelector('.login-container');
          const profile=document.querySelector('.bottom-channel a[href^="/user/profile/"]');
          const authenticated=typeof value==='boolean'?value:!!profile&&!modal;
          const qr=modal?.querySelector('.qrcode-img');
          if (!authenticated && !modal && !window.__jiyingLoginRequested) {
            const trigger=document.querySelector('.bottom-menu-component');
            if (trigger) {window.__jiyingLoginRequested=true; trigger.click();}
          }
          const verification=Array.from(document.querySelectorAll('[id*="captcha"],[class*="captcha"],iframe'))
            .some(e=>{const r=e.getBoundingClientRect();return r.width>100&&r.height>40&&getComputedStyle(e).visibility!=='hidden';});
          return {authenticated,qrReady:!!qr&&qr.complete&&qr.naturalWidth>0,verification,
            qrStatus:modal?.querySelector('.qrcode .status')?.innerText||''};
        })();
        """;
    internal const string XiaohongshuRefreshScript = """
        (()=>{
          const refresh=document.querySelector('.qrcode .status .refresh');
          if (!refresh) return false;refresh.click();return true;
        })()
        """;

    internal Task<bool> TrySaveXiaohongshuLoginAsync(bool authenticated, IReadOnlyList<WebsiteCookie> cookies) =>
        TrySavePlatformLoginAsync(authenticated, cookies);
}
