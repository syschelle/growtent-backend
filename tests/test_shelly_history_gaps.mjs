import fs from 'node:fs';import assert from 'node:assert/strict';import vm from 'node:vm';
const source=fs.readFileSync(new URL('../api/app.py',import.meta.url),'utf8');
function extract(name){const a=source.indexOf('function '+name+'(');assert.ok(a>=0);let i=source.indexOf('{',a)+1,d=1;while(d){d+=(source[i]==='{')-(source[i]==='}');i++;}return source.slice(a,i);}
const context=vm.createContext({});
vm.runInContext(['finiteNumber','shellyHistoryPower'].map(extract).join('\n'),context);
for(const key of ['mainW','lightW','humidifierW','heatmatW','exhaustW']){
 context.key=key;context.points=[{[key]:4.8},{[key]:null},{[key]:4.7},{[key]:0},{}, {[key]:''},{[key]:false},{[key]:'5.12'}];
 assert.deepEqual(Array.from(vm.runInContext('points.map(p=>shellyHistoryPower(p,key))',context)),[4.8,null,4.7,0,null,null,null,5.1]);
 assert.ok(source.includes("const "+key+" = points.map(p => shellyHistoryPower(p,'"+key+"'));"));
}
console.log('Production Shelly history mappers: missing stays a gap, true zero remains zero for all five power series');

// Power charts use actual timestamps, not evenly spaced category labels.
// Only bounded short gaps are connected; no synthetic Watt values are added.
vm.runInContext(['shellyChartSeries','buildSingleChart','legendLabelsWithCurrent'].map(extract).join('\n'),context);
const stamps=seconds=>seconds.map(s=>new Date(Date.UTC(2026,0,1)+s*1000).toISOString());
function series(seconds,values){
 context.timestamps=stamps(seconds);context.values=values;
 return JSON.parse(vm.runInContext('JSON.stringify(shellyChartSeries(timestamps,values))',context));
}
const ys=s=>s.map(p=>p.y);
assert.deepEqual(ys(series([0,20,40],[26.7,null,26.8])),[26.7,26.8]);
assert.equal(series([0,20,40],[26.7,null,26.8])[1].bridge,true);
assert.deepEqual(ys(series([0,60,120],[0,null,0])),[0,0]);
assert.deepEqual(ys(series([0,60,121],[0,null,0])),[0,null,0]);
assert.deepEqual(ys(series([0,600],[26.7,26.8])),[26.7,null,26.8]); // no rows during outage
assert.deepEqual(ys(series([0,20,40,60,80],[null,0,null,1,null])),[null,0,1,null]);
assert.deepEqual(ys(series([0,20,40],[null,null,null])),[null,null,null]);
assert.deepEqual(ys(series([0,20,40],[0,false,0])),[0,0]);
assert.deepEqual(ys(series([0,20,40,60],[1,null,null,2])),[1,2]);
const large=Array(150000).fill(null);context.timestamps=large.map((_,i)=>new Date(Date.UTC(2026,0,1)+i*1000).toISOString());context.values=large;
assert.equal(vm.runInContext('shellyChartSeries(timestamps,values).length',context),large.length);
let chartConfig;
context.Chart=class {constructor(ctx,cfg){chartConfig=cfg;}};
context.Chart.defaults={plugins:{legend:{labels:{generateLabels:chart=>chart.data.datasets.map((ds,i)=>({text:ds.label,datasetIndex:i}))}}}};
context.document={getElementById:()=>({})};
context.chartLegendColor=()=>'#fff';
context.currentLang='de';
context.timestamps=stamps([0,20,40,200,220]);context.values=[0,null,0,5,null];
vm.runInContext("buildSingleChart('lightWChart', [], 'Light W', values, '#ff0', 'W', 0, timestamps)",context);
assert.equal(chartConfig.options.scales.x.type,'linear');
assert.deepEqual(Array.from(chartConfig.data.datasets[0].data,p=>p.y),[0,0,null,5,null]);
assert.equal(chartConfig.data.datasets[0].spanGaps,false);
assert.equal(chartConfig.data.datasets[0].segment,undefined);
assert.equal(chartConfig.data.datasets[0].borderDash,undefined);
assert.equal(chartConfig.options.plugins.subtitle.display,true);
assert.equal(chartConfig.options.plugins.tooltip.filter({datasetIndex:1,raw:{y:0}}),false);
assert.equal(chartConfig.options.plugins.tooltip.filter({datasetIndex:0,raw:{y:0}}),true);
assert.equal(chartConfig.options.plugins.tooltip.filter({datasetIndex:0,raw:{y:null}}),false);
assert.equal(chartConfig.options.plugins.legend.labels.generateLabels({data:chartConfig.data})[0].text,'Light W: -');
for(const chart of ['mainWChart','lightWChart','humidifierWChart','heatmatWChart','exhaustWChart']){
 assert.match(source,new RegExp("buildSingleChart\\('"+chart+"'[^\\n]*historyTimestamps\\)"));
}
console.log('Shelly chart: solid short connections, long outages, real zeros, no extrapolation, timestamp axis and actual-only tooltips passed');
