document.addEventListener('DOMContentLoaded', () => {
  const today = new Date();
  const localDate = new Date(today.getTime() - today.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  document.querySelectorAll('input[type="date"]').forEach((input) => { if (!input.min) input.min = localDate; });

  const list = document.querySelector('#orders-live');
  if (list) {
    const refresh = async () => {
      try {
        const res = await fetch(list.dataset.tickUrl, { method: 'POST', headers: {'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8'}, body: new URLSearchParams({csrf_token:list.dataset.csrfToken}), cache:'no-store' });
        if (!res.ok) return; const data = await res.json();
        let needsReload=false;
        (data.orders || []).forEach((o) => { const row=list.querySelector(`[data-order-row="${Number(o.id)}"]`); if(!row)return; const p=Math.max(0,Math.min(100,Number(o.progress)||0)); const t=row.querySelector('[data-order-progress]'); const bar=row.querySelector('[data-order-progress-bar]'); const status=row.querySelector('[data-order-status]'); if(status && status.textContent.trim()==='製造中' && o.status!=='製造中') needsReload=true; if(t)t.textContent=o.status==='製造中'?`${p}%`:'—'; if(bar)bar.style.width=`${p}%`; });
        if(needsReload){window.location.reload();return;}
      } catch (_) {}
    }; refresh(); window.setInterval(refresh, 5000);
  }

  const detail = document.querySelector('#order-progress-live');
  if (detail) {
    const refresh = async () => {
      try {
        const res=await fetch(detail.dataset.tickUrl,{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8'},body:new URLSearchParams({csrf_token:detail.dataset.csrfToken}),cache:'no-store'});
        if(!res.ok)return; const data=await res.json(); if(!data.order)return; const o=data.order; const p=Math.max(0,Math.min(100,Number(o.progress)||0));
        const text=document.querySelector('#detail-order-progress'); if(text){text.textContent=`${p}%`;text.hidden=o.status!=='製造中';}
        const bar=document.querySelector('#estimated-progress-bar'); if(bar)bar.style.width=`${p}%`;
        const value=document.querySelector('#estimated-progress-value'); if(value)value.textContent=`${p}%`;
        if(o.status && o.status!=='製造中'){ window.location.reload(); return; }
      } catch (_) {}
    }; refresh(); window.setInterval(refresh,5000);
  }
});
