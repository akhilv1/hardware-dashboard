const assert=require('node:assert/strict');
const {models,ratio,ssdDrives}=require('./resource-dials.js');
assert.equal(ratio(undefined,100),null);assert.equal(ratio(1,0),null);assert.equal(ratio(120,100),100);
const memory={used_bytes:75,total_bytes:100,timestamp:1},storage={totals:{used_bytes:10,available_bytes:90},timestamp:1};
const pve={timestamp:1,guest_storage:[{vmid:100,status:'ok',filesystems:[{mountpoint:'/volume2',used_bytes:73,total_bytes:100},{mountpoint:'/volume2',used_bytes:73,total_bytes:100}]},{vmid:101,status:'unavailable'}],guests:[{type:'qemu',status:'running'},{type:'lxc',status:'stopped'}]};
const d=models([{subsystem:'host',name:'cpu_pct',value:7,ts:1}],memory,storage,pve,{proxmox_available:true});
assert.equal(d.length,5);assert.equal(d[2].value,10);assert.equal(d[3].value,73);assert.match(d[3].note,/1 of 2/);assert.equal(d[4].display,'1 / 2');
const g=models([{subsystem:'gpu',name:'gpu0_util_gpu_pct',value:20,ts:1},{subsystem:'gpu',name:'gpu1_util_gpu_pct',value:60,ts:1},{subsystem:'gpu',name:'gpu0_mem_total_bytes',value:100,ts:1},{subsystem:'gpu',name:'gpu0_mem_used_bytes',value:25,ts:1}],memory,storage,null,{gpus:[{}]});
assert.equal(g.length,5);assert.equal(g[2].value,40);assert.equal(g[3].value,25);
assert.equal(models([],null,null,null,{}).length,3);
console.log('Resource dials: missing values, mirror deduplication, partial guest reporting, GPU aggregation passed');

// SSD-only storage: HDDs excluded, EFI ignored, unmounted partitions are unmeasured (not free).
const G=2**30,part=(name,size,extra={})=>({name,type:'part',size,children:[],...extra});
const layout={timestamp:1,totals:{used_bytes:999*G,available_bytes:999*G},drives:[
 {name:'sda',type:'disk',rota:true,size:8000*G,children:[part('sda1',8000*G,{filesystem_id:'8:1',mounts:['/tank'],usage:{used_bytes:2000*G,total_bytes:8000*G}})]},
 {name:'nvme0n1',type:'disk',rota:false,model:'Example SSD A',device:'/dev/nvme0n1',size:1000*G,children:[
  part('nvme0n1p1',1*G,{auxiliary:true}),part('nvme0n1p2',250*G,{fstype:'apfs'}),
  part('nvme0n1p3',749*G,{filesystem_id:'259:3',fstype:'exfat',mounts:['/shared'],usage:{used_bytes:600*G,total_bytes:750*G}})]},
 {name:'nvme1n1',type:'disk',rota:false,model:'Example SSD B',size:500*G,children:[
  part('nvme1n1p1',1*G,{auxiliary:true,filesystem_id:'259:4',mounts:['/boot/efi'],usage:{used_bytes:1,total_bytes:1*G}}),
  part('nvme1n1p2',499*G,{filesystem_id:'259:5',mounts:['/'],usage:{used_bytes:200*G,total_bytes:500*G}})]},
 {name:'nvme2n1',type:'disk',rota:false,size:256*G,children:[part('nvme2n1p1',256*G)]}]};
const ssd=ssdDrives(layout);
assert.equal(ssd.length,3);assert.ok(!ssd.some(d=>d.name==='sda'));
assert.equal(ssd[0].used_pct,80);assert.equal(ssd[0].unmeasured_bytes,250*G);assert.equal(ssd[0].filesystems.length,1);
assert.equal(ssd[1].used_pct,40);assert.equal(ssd[1].unmeasured_bytes,0);assert.equal(ssd[1].filesystems.length,1);
assert.equal(ssd[2].used_pct,null);assert.equal(ssd[2].used_bytes,null);assert.equal(ssd[2].unmeasured_bytes,256*G);
const s=models([],memory,layout,null,{})[1+1];
assert.equal(s.title,'SSD storage');assert.equal(s.value,800/1250*100);assert.match(s.note,/2 SSDs/);assert.match(s.note,/not mounted/);
assert.equal(models([],memory,{timestamp:1,totals:{used_bytes:10,available_bytes:90},drives:[layout.drives[0]]},null,{})[2].title,'Storage');
console.log('SSD storage: HDD exclusion, unmounted partitions, auxiliary partitions, fallback passed');
