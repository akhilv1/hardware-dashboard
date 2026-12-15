(() => {
  'use strict';
  const finite=Number.isFinite;
  const ratio=(used,total)=>finite(used)&&finite(total)&&used>=0&&total>0?Math.min(100,Math.max(0,used/total*100)):null;
  const bytes=value=>{if(!finite(value))return '—';let i=0;while(value>=1024&&i<4){value/=1024;i++;}return `${value.toFixed(i?1:0)} ${['B','KiB','MiB','GiB','TiB'][i]}`;};
  const quantity=(used,total)=>`${bytes(used)} / ${bytes(total)}`;
  // Solid-state drives only (lsblk ROTA=0). A drive's measured capacity is the sum of its
  // mounted filesystems; non-auxiliary partitions that are not mounted (an APFS macOS
  // volume, say) stay "unmeasured" rather than being counted as free or used.
  function ssdDrives(storage) {
    const drives=[];
    for(const drive of storage?.drives||[]){
      if(drive?.type!=='disk'||drive.rota!==false)continue;
      const seen=new Set(),filesystems=[];let unmeasured=0;
      const walk=node=>{
        const u=node.usage;
        if(u&&finite(u.used_bytes)&&finite(u.total_bytes)&&u.total_bytes>0&&u.used_bytes>=0){
          const key=node.filesystem_id||node.device||node.name;
          if(!node.auxiliary&&!seen.has(key)){seen.add(key);filesystems.push({name:node.name,fstype:node.fstype||null,mount:(node.mounts||[])[0]||null,used_bytes:Math.min(u.used_bytes,u.total_bytes),total_bytes:u.total_bytes});}
          return true;
        }
        let measuredChild=false;for(const child of node.children||[])if(walk(child))measuredChild=true;
        if(!measuredChild&&node!==drive&&!node.auxiliary&&!(node.children||[]).length&&finite(node.size))unmeasured+=node.size;
        return measuredChild;
      };
      walk(drive);
      const used=filesystems.reduce((sum,f)=>sum+f.used_bytes,0),total=filesystems.reduce((sum,f)=>sum+f.total_bytes,0);
      drives.push({name:drive.name,device:drive.device||null,model:drive.model||null,size_bytes:finite(drive.size)?drive.size:null,
        used_bytes:filesystems.length?used:null,measured_bytes:filesystems.length?total:null,unmeasured_bytes:unmeasured,filesystems,
        used_pct:filesystems.length?ratio(used,total):null});
    }
    return drives;
  }
  function models(latest,memory,storage,proxmox,info={}) {
    const metric=(sub,name)=>latest.find(m=>m.subsystem===sub&&m.name===name)?.value;
    const ts=Math.max(0,...latest.map(m=>m.ts).filter(finite));
    const cpu=metric('host','cpu_pct');
    const totals=storage?.totals,ssds=ssdDrives(storage).filter(d=>finite(d.measured_bytes));
    const ssdUsed=ssds.reduce((sum,d)=>sum+d.used_bytes,0),ssdTotal=ssds.reduce((sum,d)=>sum+d.measured_bytes,0),ssdUnmeasured=ssds.reduce((sum,d)=>sum+d.unmeasured_bytes,0);
    const storageDial=ssds.length
      ?{id:'storage',title:'SSD storage',value:ratio(ssdUsed,ssdTotal),detail:`${bytes(ssdUsed)} used · ${bytes(ssdTotal-ssdUsed)} free`,note:`${ssds.length} SSD${ssds.length===1?'':'s'} · mounted filesystems`+(ssdUnmeasured>0?` · ${bytes(ssdUnmeasured)} not mounted`:''),ts:storage?.timestamp,source:'storage',maxAge:90}
      :{id:'storage',title:info.proxmox_available?'Host storage':'Storage',value:ratio(totals?.used_bytes,finite(totals?.used_bytes)&&finite(totals?.available_bytes)?totals.used_bytes+totals.available_bytes:null),detail:finite(totals?.used_bytes)?`${bytes(totals.used_bytes)} used · ${bytes(totals.available_bytes)} free`:'Usage unavailable',note:'Mounted filesystems · host-visible capacity',ts:storage?.timestamp,source:'storage',maxAge:90};
    const result=[
      {id:'cpu',title:'CPU',value:finite(cpu)?cpu:null,detail:'Total processor utilization',ts,kind:'activity'},
      {id:'memory',title:'Memory',value:ratio(memory?.used_bytes,memory?.total_bytes),detail:quantity(memory?.used_bytes,memory?.total_bytes),note:'In use · excludes reclaimable cache',ts:memory?.timestamp,source:'memory'},
      storageDial
    ];
    if(info.proxmox_available){
      const guests=proxmox?.guest_storage||[],seen=new Set();let used=0,total=0,reporting=0;
      for(const guest of guests){if(guest.status!=='ok')continue;let included=false;for(const fs of guest.filesystems||[]){const key=`${guest.vmid}:${fs.mountpoint}`;if(seen.has(key)||!finite(fs.used_bytes)||!finite(fs.total_bytes)||fs.total_bytes<=0||fs.used_bytes<0||fs.used_bytes>fs.total_bytes)continue;seen.add(key);used+=fs.used_bytes;total+=fs.total_bytes;included=true;}if(included)reporting++;}
      result.push({id:'guest-storage',title:'Guest storage',value:ratio(used,total),detail:total?quantity(used,total):'Guest usage unavailable',note:`${reporting} of ${guests.length} passthrough guests reporting · mirrors counted once`,ts:proxmox?.timestamp,source:'proxmox',maxAge:180});
      const all=proxmox?.guests,active=all?.filter(g=>g.status==='running').length;
      result.push({id:'guests',title:'VMs & LXCs',value:Array.isArray(all)&&all.length?active/all.length*100:null,display:Array.isArray(all)?`${active} / ${all.length}`:'—',detail:'Guests running',note:Array.isArray(all)?`${all.filter(g=>g.type==='qemu').length} VMs · ${all.filter(g=>g.type==='lxc').length} LXCs`:'Inventory unavailable',ts:proxmox?.timestamp,source:'proxmox',maxAge:180,kind:'activity'});
    }else{
      const load=latest.filter(m=>m.subsystem==='gpu'&&/_util_gpu_pct$/.test(m.name)&&finite(m.value));
      if(load.length||(info.gpus||[]).length){
        let used=0,total=0,count=0;
        for(const row of latest.filter(m=>m.subsystem==='gpu'&&/_mem_total_bytes$/.test(m.name))){const amount=metric('gpu',row.name.replace('_total_','_used_'));if(finite(row.value)&&row.value>0&&finite(amount)&&amount>=0){used+=amount;total+=row.value;count++;}}
        result.splice(2,0,{id:'gpu',title:'GPU compute',value:load.length?load.reduce((sum,m)=>sum+m.value,0)/load.length:null,detail:`Average across ${load.length} GPU${load.length===1?'':'s'}`,ts,kind:'activity'},
          {id:'vram',title:'GPU memory',value:ratio(used,total),detail:total?quantity(used,total):'VRAM unavailable',note:`Combined across ${count} GPU${count===1?'':'s'}`,ts});
      }
    }
    return result;
  }
  if(typeof module!=='undefined'&&module.exports){module.exports={models,ratio,ssdDrives};return;}
  const make=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=text;return n;};
  const ns='http://www.w3.org/2000/svg';
  const svg=(tag,attrs)=>{const n=document.createElementNS(ns,tag);for(const [key,value] of Object.entries(attrs))n.setAttribute(key,value);return n;};
  const cache={};let busy=false,last=[],section,grid;
  async function read(key,path,age){
    const item=cache[key];if(item&&Date.now()-item.attempt<age)return;
    const next=cache[key]={...item,attempt:Date.now()};
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),5000);
    try{const response=await fetch(path,{cache:'no-store',signal:controller.signal});if(!response.ok)throw Error();next.data=await response.json();next.failed=false;}catch(_){next.failed=true;}finally{clearTimeout(timer);}
  }
  function paint(){
    const overview=document.getElementById('tab-overview');if(!overview)return;
    if(!section){section=make('section','resource-overview card wide');section.setAttribute('aria-label','Current system resources');const heading=make('div','resource-heading');heading.append(make('h2','','System resources'),make('span','resource-caption','Current readings · independent of chart range'));grid=make('div','resource-dials');section.append(heading,grid);overview.prepend(section);}
    const data=models(last,cache.memory?.data,cache.storage?.data,cache.proxmox?.data,window.neofandHostInfo||{});
    const now=Date.now()/1000;
    grid.replaceChildren(...data.map(d=>{
      const missing=!finite(d.value),stale=!missing&&(!finite(d.ts)||now-d.ts>(d.maxAge||30)||cache[d.source]?.failed);
      const card=make('article','resource-dial');card.dataset.status=missing?'unknown':stale?'stale':d.kind==='activity'?'normal':d.value>=95?'high':d.value>=85?'warm':'normal';
      card.append(make('h3','',d.title));
      const face=make('div','resource-face');const art=svg('svg',{viewBox:'0 0 180 150','aria-hidden':'true'});
      // 270-degree arc, leaving breathing room below the number.
      for(const cls of ['dial-track','dial-fill']){const p=svg('path',{d:'M 39.09 130.91 A 72 72 0 1 1 140.91 130.91',pathLength:'100',class:cls});if(cls==='dial-fill')p.setAttribute('stroke-dasharray',`${missing?0:d.value} 100`);art.append(p);}
      const value=make('strong','dial-value',d.display??(missing?'—':`${d.value.toFixed(0)}%`));face.append(art,value);
      const reading=make('div','dial-detail',d.detail);const note=make('div','dial-note',missing?'No reading available':stale?'Delayed · retained reading':d.note||'Latest sample');
      face.setAttribute('role','img');face.setAttribute('aria-label',`${d.title}: ${value.textContent}. ${d.detail}. ${note.textContent}`);
      card.title=finite(d.ts)?`Sampled ${new Date(d.ts*1000).toLocaleString()}`:'No sample';card.append(face,reading,note);return card;
    }));
    paintSsds(now);
  }
  // One pie per SSD: used, free, and capacity that is not mounted (unmeasured).
  let ssdSection,ssdGrid;
  function paintSsds(now){
    const storage=cache.storage?.data,drives=ssdDrives(storage);
    if(!drives.length){if(ssdSection)ssdSection.hidden=true;return;}
    if(!ssdSection){
      ssdSection=make('section','ssd-usage card wide');ssdSection.setAttribute('aria-label','SSD usage per drive');
      const heading=make('div','resource-heading');heading.append(make('h2','','SSD usage'),make('span','resource-caption','Per drive · mounted filesystems'));
      ssdGrid=make('div','ssd-pies');ssdSection.append(heading,ssdGrid);section.after(ssdSection);
    }
    ssdSection.hidden=false;
    const stale=!finite(storage?.timestamp)||now-storage.timestamp>90||cache.storage?.failed;
    ssdGrid.replaceChildren(...drives.map(d=>{
      const card=make('article','ssd-pie');const pct=d.used_pct;
      card.dataset.status=!finite(pct)?'unknown':stale?'stale':pct>=95?'high':pct>=85?'warm':'normal';
      const whole=(d.measured_bytes||0)+d.unmeasured_bytes;
      const parts=finite(d.measured_bytes)?[['used',d.used_bytes],['free',d.measured_bytes-d.used_bytes],['unmeasured',d.unmeasured_bytes]]:[['unmeasured',d.unmeasured_bytes||1]];
      const art=svg('svg',{viewBox:'0 0 120 120','aria-hidden':'true'});
      art.append(svg('circle',{cx:60,cy:60,r:42,class:'pie-track'}));
      let offset=0;
      for(const [cls,amount] of parts){
        if(!(amount>0)||!(whole>0))continue;const share=amount/whole*100;
        art.append(svg('circle',{cx:60,cy:60,r:42,pathLength:'100',class:'pie-'+cls,'stroke-dasharray':`${share} ${100-share}`,'stroke-dashoffset':String(25-offset)}));
        offset+=share;
      }
      const face=make('div','ssd-face');face.append(art,make('strong','dial-value',finite(pct)?`${pct.toFixed(0)}%`:'—'));
      const label=[d.model,d.device].filter(Boolean).join(' · ')||d.name;
      const detail=finite(d.measured_bytes)?`${bytes(d.used_bytes)} / ${bytes(d.measured_bytes)} used`:'No mounted filesystem';
      const notes=[];
      if(d.unmeasured_bytes>0)notes.push(`${bytes(d.unmeasured_bytes)} not mounted`);
      for(const f of d.filesystems)notes.push(`${f.mount||f.name}${f.fstype?` (${f.fstype})`:''} ${ratio(f.used_bytes,f.total_bytes).toFixed(0)}%`);
      if(stale)notes.unshift('Delayed · retained reading');
      face.setAttribute('role','img');face.setAttribute('aria-label',`${label}: ${finite(pct)?pct.toFixed(0)+'% used':'usage unavailable'}. ${detail}.`);
      const legend=make('div','ssd-legend');
      for(const [cls,text] of [['used','Used'],['free','Free'],['unmeasured','Not mounted']])if(parts.some(([c,a])=>c===cls&&a>0)){const item=make('span','');item.append(make('i','swatch pie-'+cls),document.createTextNode(text));legend.append(item);}
      card.append(make('h3','',d.model||d.name),make('div','ssd-device',d.device||d.name),face,make('div','dial-detail',detail),legend,make('div','dial-note',notes.join(' · ')||'Latest sample'));
      card.title=finite(storage?.timestamp)?`Sampled ${new Date(storage.timestamp*1000).toLocaleString()}`:'No sample';
      return card;
    }));
  }
  window.neofandResourcesUpdate=async latest=>{
    last=latest||[];
    if(document.getElementById('tab-overview')?.hidden||busy)return;
    paint();busy=true;
    try{await Promise.all([read('memory','/hardware/api/host-memory',2000),read('storage','/hardware/api/host-storage',30000),...(window.neofandHostInfo?.proxmox_available?[read('proxmox','/hardware/api/proxmox',30000)]:[])]);paint();}finally{busy=false;if(window.neofandHostInfo?.proxmox_available&&!cache.proxmox)window.neofandResourcesUpdate(last);}
  };
  document.addEventListener('DOMContentLoaded',()=>{if(typeof state!=='undefined')window.neofandResourcesUpdate(state.latest);});
  // Saved readings shown at startup: re-read live ones as soon as they are in.
  window.addEventListener('chassisdeck:fresh',()=>{for(const item of Object.values(cache))item.attempt=0;});
})();
