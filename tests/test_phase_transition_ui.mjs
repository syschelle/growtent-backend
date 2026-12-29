import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const source=fs.readFileSync(new URL('../api/app.py',import.meta.url),'utf8');
const start=source.indexOf('          // BEGIN FLOWERING SCHEDULE UI');
const end=source.indexOf('          // END FLOWERING SCHEDULE UI',start);
assert.ok(start>=0&&end>start);
const elements=new Map();
const el=id=>{if(!elements.has(id))elements.set(id,{value:'',checked:false,style:{},setAttribute(){}});return elements.get(id)};
const ctx=vm.createContext({document:{getElementById:el},tr:key=>key,txt:(id,value)=>el(id).textContent=value,
  profileDateInputs:{floweringStart:'dbProfileFlower',dryingStart:'dbProfileDry'},Date});
vm.runInContext(source.slice(start,end),ctx);
const cycle=(on,off)=>JSON.parse(vm.runInContext(`JSON.stringify(floweringCycle(${JSON.stringify(on)},${JSON.stringify(off)}))`,ctx));
assert.deepEqual(cycle('08:00','20:00'),{day:720,night:720,on:480,off:1200});
assert.deepEqual(cycle('19:30','07:30'),{day:720,night:720,on:1170,off:450});
assert.deepEqual(cycle('06:00','00:00'),{day:1080,night:360,on:360,off:0});
assert.deepEqual(cycle('08:15','21:00'),{day:765,night:675,on:495,off:1260});
for(const [on,off] of [['08:00','08:00'],['24:00','20:00'],['','20:00'],['12:00','15:99']])assert.equal(cycle(on,off),null);
assert.equal(vm.runInContext('floweringTime(1170+720)',ctx),'07:30');
assert.equal(vm.runInContext('floweringDuration(765)',ctx),'12 h 45 min');
// Actual production controls: preview across midnight, custom duration,
// selected phase determines whether hours are required, and dry hides times.
el('dbProfilePhase').value='2';el('dbProfileFlower').value='2026-12-05';
el('dbFlowerOn').value='19:30';el('dbFlowerOff').value='07:30';
ctx.model={loaded:true,busy:false,original:{currentPhase:1},flowerPhase:2,flowerPreview:{enabled:true,on_time:'08:00',off_time:'02:00'},deletes:new Set()};
assert.equal(vm.runInContext('syncFloweringControls(model)',ctx),false);
assert.match(el('dbFlowerTimeline').style.background,/linear-gradient/);
assert.match(el('dbFlowerDuration').textContent,/12 h.*12 h/);
el('dbFlowerOff').value='19:30';assert.equal(vm.runInContext('syncFloweringControls(model)',ctx),true);
el('dbProfilePhase').value='3';el('dbProfileDry').value='2026-12-20';
ctx.model={...ctx.model,flowerPhase:3,flowerPreview:{enabled:true,output:true}};
assert.equal(vm.runInContext('syncFloweringControls(model)',ctx),false);
assert.equal(el('dbFlowerTimeControls').hidden,true);
assert.equal(el('dbFlowerDryNotice').hidden,false);
console.log('Phase transition timeline, custom and midnight cycles, invalid times, dry controls passed');
