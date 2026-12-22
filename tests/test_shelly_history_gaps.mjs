import fs from 'node:fs';import assert from 'node:assert/strict';import vm from 'node:vm';
const source=fs.readFileSync(new URL('../api/app.py',import.meta.url),'utf8');
function extract(name){const a=source.indexOf('function '+name+'(');assert.ok(a>=0);let i=source.indexOf('{',a)+1,d=1;while(d){d+=(source[i]==='{')-(source[i]==='}');i++;}return source.slice(a,i);}
const context=vm.createContext({});
vm.runInContext(['finiteNumber','shellyHistoryPower'].map(extract).join('\n'),context);
for(const key of ['mainW','lightW','humidifierW','heatmatW','exhaustW']){
 context.key=key;context.points=[{[key]:4.8},{[key]:null},{[key]:4.7},{[key]:0},{}, {[key]:''},{[key]:false},{[key]:'5.12'}];
 assert.deepEqual(Array.from(vm.runInContext('points.map(p=>shellyHistoryPower(p,key))',context)),[5,null,5,0,null,null,null,5]);
 assert.ok(source.includes("const "+key+" = rowsForPower('"+key+"').map(p => shellyHistoryPower(p,'"+key+"'));"));
}
console.log('Production Shelly history mappers: missing remains null, true zero remains zero for all five power series');

// Power charts use actual timestamps, not evenly spaced category labels.
// All gaps are connected visually; no synthetic Watt values are added.
vm.runInContext(['shellyChartSeries','buildSingleChart','legendLabelsWithCurrent'].map(extract).join('\n'),context);
const stamps=seconds=>seconds.map(s=>new Date(Date.UTC(2026,0,1)+s*1000).toISOString());
function series(seconds,values){
 context.timestamps=stamps(seconds);context.values=values;
 return JSON.parse(vm.runInContext('JSON.stringify(shellyChartSeries(timestamps,values))',context));
}
const ys=s=>s.map(p=>p.y);
assert.deepEqual(ys(series([0,20,40],[26.7,null,26.8])),[26.7,null,26.8]);
assert.deepEqual(ys(series([0,60,120],[0,null,0])),[0,null,0]);
assert.deepEqual(ys(series([0,60,121],[0,null,0])),[0,null,0]);
assert.deepEqual(ys(series([0,86400],[26.7,26.8])),[26.7,26.8]); // no artificial nulls
assert.deepEqual(ys(series([0,20,40,60,80],[null,0,null,1,null])),[null,0,null,1,null]);
assert.deepEqual(ys(series([0,20,40],[null,null,null])),[null,null,null]);
assert.deepEqual(ys(series([0,20,40],[0,false,0])),[0,null,0]);
assert.deepEqual(ys(series([0,20,40,60],[1,null,null,2])),[1,null,null,2]);
const large=Array(150000).fill(null);context.timestamps=large.map((_,i)=>new Date(Date.UTC(2026,0,1)+i*1000).toISOString());context.values=large;
assert.equal(vm.runInContext('shellyChartSeries(timestamps,values).length',context),large.length);
let chartConfig;
context.Chart=class {constructor(ctx,cfg){chartConfig=cfg;}};
context.Chart.defaults={plugins:{legend:{labels:{generateLabels:chart=>chart.data.datasets.map((ds,i)=>({text:ds.label,datasetIndex:i}))}}}};
context.document={getElementById:()=>({})};
context.chartLegendColor=()=>'#fff';
context.currentLang='de';
context.timestamps=stamps([0,20,40,2000,2200]);context.values=[0,null,0,5,null];
vm.runInContext("buildSingleChart('lightWChart', [], 'Light W', values, '#ff0', 'W', 0, timestamps)",context);
assert.equal(chartConfig.options.scales.x.type,'linear');
assert.equal(chartConfig.options.scales.y.ticks.precision,0);
assert.equal(chartConfig.data.datasets[0].legendDecimals,0);
assert.deepEqual(Array.from(chartConfig.data.datasets[0].data,p=>p.y),[0,null,0,5,null]);
assert.ok(chartConfig.data.datasets.every(ds=>ds.spanGaps===true));
assert.equal(chartConfig.data.datasets[0].segment,undefined);
assert.equal(chartConfig.data.datasets[0].borderDash,undefined);
assert.equal(chartConfig.options.plugins.subtitle,undefined);
assert.ok(!source.includes("Kurze Messlücken bis 2 min verbunden"));
assert.equal(chartConfig.options.plugins.tooltip.filter({datasetIndex:1,raw:{y:0}}),false);
assert.equal(chartConfig.options.plugins.tooltip.filter({datasetIndex:0,raw:{y:0}}),true);
assert.equal(chartConfig.options.plugins.tooltip.filter({datasetIndex:0,raw:{y:null}}),false);
assert.equal(chartConfig.options.plugins.legend.labels.generateLabels({data:chartConfig.data})[0].text,'Light W: -');
for(const chart of ['mainWChart','lightWChart','humidifierWChart','heatmatWChart','exhaustWChart']){
 assert.match(source,new RegExp("buildSingleChart\\('"+chart+"'[^\\n]*historyTimestamps\\?\\.[a-zA-Z]+\\)"));
}
vm.runInContext("buildSingleChart('extTempChart', ['a','b','c'], 'Temperature', [20,null,21], '#ff0', 'C')",context);
assert.ok(chartConfig.data.datasets.every(ds=>ds.spanGaps===false));
console.log('Shelly chart: solid connections across all gaps, real zeros, no extrapolation, no subtitle, actual timestamps and climate isolation passed');

// Run the actual bundled Chart.js engine with a minimal canvas context.
// This verifies computed line geometry, not just chart options.
const {createRequire}=await import('node:module');
const RealChart=createRequire(import.meta.url)('../api/static/chart.umd.js');
const canvas={width:900,height:300,style:{}};
const noop=()=>{};
const drawingContext=new Proxy({canvas,measureText:s=>({width:String(s).length*6}),getLineDash:()=>[]},{get:(obj,key)=>key in obj?obj[key]:noop});
canvas.getContext=()=>drawingContext;
const buildRealChart=new Function('Chart','document', ['finiteNumber','shellyChartSeries','buildSingleChart','legendLabelsWithCurrent','chartLegendColor'].map(extract).join('\n')+'\nreturn buildSingleChart;')(RealChart,{getElementById:()=>canvas,documentElement:{getAttribute:()=> 'dark'}});
const realTimes=stamps([0,20,40,2000,2200,2400,2600]), realValues=[0,null,0,5,null,2,null];
for(const id of ['mainWChart','lightWChart','humidifierWChart','heatmatWChart','exhaustWChart']){
 const chart=buildRealChart(id,[], 'Power W', realValues,'#ff0','W',0,realTimes);
 try{
  const meta=chart.getDatasetMeta(0);
  assert.deepEqual(meta.dataset.segments.map(s=>[s.start,s.end]),[[0,5]]);
  assert.deepEqual(meta._parsed.map(p=>p.y),realValues);
  assert.deepEqual(meta.dataset.options.borderDash,[]);
  assert.equal(chart.options.plugins.subtitle.display,false);
 }finally{chart.destroy();}
}
console.log('Bundled Chart.js geometry: all five power charts have one solid segment, including gaps longer than 30 minutes');
