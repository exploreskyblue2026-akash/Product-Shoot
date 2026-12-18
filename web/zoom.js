// Click any product picture to see it large, in place (no download, no new tab). Esc or click to close.
(function(){
  function show(src,alt){src=(src||"").replace(/([?&])w=\d+(&|$)/,(m,a,b)=>b?a:"");let z=document.getElementById("zoom");
    if(!z){z=document.createElement("div");z.id="zoom";z.setAttribute("role","dialog");z.setAttribute("aria-label","Enlarged image");
      z.style.cssText="position:fixed;inset:0;background:rgba(0,0,0,.9);display:none;align-items:center;justify-content:center;z-index:9999;cursor:zoom-out;padding:24px";
      z.innerHTML='<img style="max-width:95vw;max-height:92vh;border-radius:10px;box-shadow:0 10px 40px #000;background:#fff"><div style="position:absolute;top:14px;right:22px;color:#fff;font-size:28px">✕</div><div class="zc" style="position:absolute;bottom:14px;color:#fff;font-size:14px"></div>';
      z.onclick=()=>z.style.display="none";document.addEventListener("keydown",e=>{if(e.key=="Escape")z.style.display="none"});document.body.appendChild(z)}
    z.querySelector("img").src=src;z.querySelector(".zc").textContent=alt||"";z.style.display="flex"}
  window.zoom=window.zoom||show;
  document.addEventListener("click",e=>{const im=e.target.closest&&e.target.closest("img");
    if(!im||im.closest("header,.brand,#zoom,a,button,label,[data-act],[data-retry],[data-rm],[data-addkey],[data-shot]")||im.onclick||im.src.startsWith("data:"))return;
    if((im.naturalWidth||0)<40)return;e.preventDefault();show(im.src,im.alt)});
  document.addEventListener("mouseover",e=>{const im=e.target.closest&&e.target.closest("img");if(im&&!im.closest("header,.brand,a,button,label")&&!im.src.startsWith("data:"))im.style.cursor="zoom-in"});
})();
