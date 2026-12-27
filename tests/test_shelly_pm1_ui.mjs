import fs from 'node:fs';import vm from 'node:vm';import assert from 'node:assert/strict';
const source=fs.readFileSync(new URL('../api/app.py',import.meta.url),'utf8');
function extract(name){const a=source.indexOf('function '+name+'(');assert.ok(a>=0);let i=source.indexOf('{',a)+1,d=1;while(d){d+=(source[i]==='{')-(source[i]==='}');i++;}return source.slice(a,i);}
const container={innerHTML:'',querySelectorAll:()=>[]};
const context=vm.createContext({document:{getElementById:()=>container},tr:k=>({on:'AN',off:'AUS'}[k]||k),shellyIcon:()=>'',shellyName:k=>k,formatShellyChangeTime:()=>'-',shellyLastSwitches:{},shellyLastActivity:{},shellyLastActivityDirect:{},shellyMainDirectTs:null});
vm.runInContext(['finiteNumber','normalizeShellyDeviceFromPayload','applyDirectShellyReading','applyMainShellyConfig','recentShellyStates','escHtml','renderShellyDevices'].map(extract).join('\n'),context);
context.data={'settings.shelly.heatmat.ip':'192.0.2.1','settings.shelly.heatmat.gen':3,'cur.shelly.heatmat.isOn':true,'cur.shelly.heatmat.Watt':46.1,'cur.shelly.heatmat.Wh':40.7};
context.state={isOn:true,meteringOnly:true,Watt:46.1,Wh:40.7};
vm.runInContext("applyDirectShellyReading(data,'heatmat',state);renderShellyDevices(data,{heatmat:state})",context);
assert.match(container.innerHTML,/46\.1 W/);assert.match(container.innerHTML,/0\.041 kWh/);assert.match(container.innerHTML,/shelly-card-on/);assert.match(container.innerHTML,/>AN</);assert.doesNotMatch(container.innerHTML,/data-shelly-toggle/);
context.state={isOn:true,meteringOnly:true,Watt:null,Wh:null};
vm.runInContext("applyDirectShellyReading(data,'heatmat',state);renderShellyDevices(data,{heatmat:state})",context);
assert.equal(context.data['cur.shelly.heatmat.Watt'],46.1);assert.equal(context.data['cur.shelly.heatmat.Wh'],40.7);
assert.doesNotMatch(container.innerHTML,/46\.1 W|0\.0 W/); // reachable but missing power remains unavailable
context.state={isOn:true,meteringOnly:true,Watt:0,Wh:40.7};
vm.runInContext("renderShellyDevices(data,{heatmat:state})",context);assert.match(container.innerHTML,/0\.0 W/);assert.match(container.innerHTML,/>AN</);
context.state={isOn:false,meteringOnly:true,Watt:0,Wh:40.7};
vm.runInContext("renderShellyDevices(data,{heatmat:state})",context);assert.match(container.innerHTML,/shelly-card-off\b/);assert.match(container.innerHTML,/>AUS</);
console.log('PM1 live direct state and production dashboard: actual power, null, genuine zero, read-only passed');

// The main switch must remain visible and switchable without ESP history.
context.data={};context.config={ip:'http://192.168.1.1',gen:2,meteringOnly:false};
context.state={isOn:false,Watt:0,Wh:1200,meteringOnly:false};
vm.runInContext("applyMainShellyConfig(data,config,state);renderShellyDevices(data,{main:state})",context);
assert.match(container.innerHTML,/data-shelly-toggle="main"/);
assert.match(container.innerHTML,/>AUS</);
assert.match(container.innerHTML,/0\.0 W/);
assert.match(container.innerHTML,/192\.168\.1\.1/);
context.state=null;
vm.runInContext("applyMainShellyConfig(data,config,state);renderShellyDevices(data,{})",context);
assert.match(container.innerHTML,/data-shelly-toggle="main"/);
assert.match(container.innerHTML,/>OFFLINE</);
assert.match(container.innerHTML,/shelly-card-offline/);
assert.match(container.innerHTML,/0\.0 W/);
context.config.meteringOnly=true;
vm.runInContext("applyMainShellyConfig(data,config,state);renderShellyDevices(data,{})",context);
assert.doesNotMatch(container.innerHTML,/data-shelly-toggle/);
context.config=null;
vm.runInContext("applyMainShellyConfig(data,config,state);renderShellyDevices(data,{})",context);
assert.doesNotMatch(container.innerHTML,/192\.168\.1\.1|data-shelly-toggle/);
console.log('Main switch: persisted OFF/zero, grey unavailable switch, PM1 read-only, explicit removal passed');

// Reproduce the powered-off tent: old ESP says heatmat/exhaust ON at
// 45.5/4.8 W, but the only fresh direct state is the OFF main relay.
context.data={};
for(const [i,key] of ['main','light','humidifier','heater','heatmat','fan','exhaust','extra'].entries()){
 context.data['settings.shelly.'+key+'.ip']='192.168.1.'+(i+1);
 context.data['cur.shelly.'+key+'.isOn']=true;
 context.data['cur.shelly.'+key+'.Watt']=key==='heatmat'?45.5:key==='exhaust'?4.8:12.3;
 context.data['cur.shelly.'+key+'.Wh']=12345;
}
context.states={main:{isOn:false,Watt:0,Wh:12345}};
const original=JSON.stringify(context.data);
vm.runInContext('renderShellyDevices(data,states)',context);
assert.equal((container.innerHTML.match(/shelly-card-offline/g)||[]).length,7);
assert.equal((container.innerHTML.match(/>OFFLINE</g)||[]).length,7);
assert.equal((container.innerHTML.match(/0\.0 W/g)||[]).length,8);
assert.equal((container.innerHTML.match(/shelly-card-off"/g)||[]).length,1);
assert.doesNotMatch(container.innerHTML,/shelly-card-on|45\.5 W|4\.8 W|12\.3 W/);
assert.match(container.innerHTML,/12\.345 kWh/); // cumulative energy is not reset
assert.match(container.innerHTML,/data-shelly-toggle="main"/);
assert.equal(JSON.stringify(context.data),original); // display-only, no synthetic measures

// Independently powered devices still use their actual state even if the
// main relay is OFF; a failed cache endpoint makes all cards unavailable.
context.states.exhaust={isOn:true,Watt:4.8,Wh:12345};
vm.runInContext('renderShellyDevices(data,states)',context);
assert.match(container.innerHTML,/shelly-card-on/);assert.match(container.innerHTML,/4\.8 W/);
assert.equal((container.innerHTML.match(/shelly-card-offline/g)||[]).length,6);
vm.runInContext('renderShellyDevices(data,{})',context);
assert.equal((container.innerHTML.match(/shelly-card-offline/g)||[]).length,8);
assert.doesNotMatch(container.innerHTML,/shelly-card-on|45\.5 W|4\.8 W/);
const loadLatest=extract('loadLatest');
assert.ok(loadLatest.indexOf('renderShellyDevices(d, directShellyStates)') < loadLatest.indexOf('await refreshPlanButtonStates()'));
assert.match(loadLatest,/let directShellyStates = \{\}/);
assert.match(loadLatest,/directShellyStates = dj.states/);
assert.match(loadLatest,/renderShellyDevices\(lastShellyCardData.data, recentShellyStates/);
assert.doesNotMatch(loadLatest,/shellyDirectFallbackUsed/);
assert.match(source,/\.shelly-card-offline \{ border:1px solid #64748b/);
assert.match(source,/\.status-offline \{ background:#475569/);
console.log('Powered-off tent: stale ESP values ignored; all unavailable devices grey/0 W, independent recovery, cumulative energy preserved and no data mutation passed');

// The direct status survives one or several missed polls only until the
// original observation is older than two minutes. No stale ESP fallback.
context.data={'settings.shelly.main.ip':'http://192.168.1.1','settings.shelly.main.gen':2,
              'settings.shelly.heatmat.ip':'192.168.1.2','settings.shelly.heatmat.gen':3};
context.now=Date.parse('2026-12-27T12:00:00Z');
context.states={main:{isOn:false,Watt:0,ip:'http://192.168.1.1',gen:2,checked_at:new Date(context.now-20000).toISOString()},
  heatmat:{isOn:true,Watt:45.5,ip:'http://192.168.1.2',gen:3,checked_at:new Date(context.now-30000).toISOString()}};
vm.runInContext('renderShellyDevices(data,recentShellyStates(data,states,now))',context);
assert.match(container.innerHTML,/45\.5 W/);assert.doesNotMatch(container.innerHTML,/OFFLINE/);
context.now+=91000;
vm.runInContext('renderShellyDevices(data,recentShellyStates(data,states,now))',context);
assert.match(container.innerHTML,/OFFLINE/);assert.doesNotMatch(container.innerHTML,/45\.5 W/);
assert.match(container.innerHTML,/0\.0 W/);assert.match(container.innerHTML,/>AUS</);
context.now-=91000;context.data['settings.shelly.heatmat.ip']='192.168.1.99';
vm.runInContext('renderShellyDevices(data,recentShellyStates(data,states,now))',context);
assert.match(container.innerHTML,/OFFLINE/);assert.doesNotMatch(container.innerHTML,/45\.5 W/);
console.log('Two-minute grace: transient failures retain last direct sample; expired and reconfigured devices go grey/zero passed');

// Only the visible IP label is normalized, even for an offline main switch.
// The stored configuration and the full URL used by the open button stay intact.
context.data={
  'settings.shelly.main.ip':'http://192.168.1.1',
  'settings.shelly.light.ip':'192.168.1.2',
  'settings.shelly.exhaust.ip':'https://192.168.1.3:8443/'
};
const addressesBefore=JSON.stringify(context.data);
vm.runInContext('renderShellyDevices(data,{})',context);
assert.match(container.innerHTML,/lblIp: 192\.168\.1\.1</);
assert.match(container.innerHTML,/lblIp: 192\.168\.1\.2</);
assert.match(container.innerHTML,/lblIp: 192\.168\.1\.3:8443</);
assert.doesNotMatch(container.innerHTML,/lblIp: https?:/);
assert.match(container.innerHTML,/data-open-shelly="http:\/\/192\.168\.1\.1"/);
assert.match(container.innerHTML,/data-open-shelly="http:\/\/192\.168\.1\.2"/);
assert.match(container.innerHTML,/data-open-shelly="https:\/\/192\.168\.1\.3:8443\/"/);
assert.match(container.innerHTML,/data-shelly-toggle="main"/);
assert.equal(JSON.stringify(context.data),addressesBefore);
console.log('Shelly IP labels: no scheme, original HTTP/HTTPS open targets and stored addresses unchanged');
