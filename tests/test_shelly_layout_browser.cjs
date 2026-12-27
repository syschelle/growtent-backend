// Exercise production dashboard CSS and Shelly rendering without any live devices.
const fs = require('node:fs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const fixture = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const roles = ['main','light','humidifier','heater','heatmat','fan','exhaust'];
(async () => {
  const browser = await chromium.launch({headless:true, ...(process.env.CHROMIUM_EXECUTABLE ? {executablePath:process.env.CHROMIUM_EXECUTABLE} : {})});
  try {
    const page = await browser.newPage({viewport:{width:1730,height:900}});
    await page.route('**/*', route => route.abort());
    await page.setContent(fixture.html);
    await page.addScriptTag({content: `
      let currentLang='de';
      function tr(key){return I18N[currentLang]?.[key]||I18N.en[key]||key;}
      const shellyLastSwitches={},shellyLastActivity={},shellyLastActivityDirect={};
      const shellyMainDirectTs=null;
      ${fixture.js}
      window.renderTestDevices=(roles,lang,offline=[])=>{
        currentLang=lang;
        const payload={},states={};
        roles.forEach((key,i)=>{
          payload['settings.shelly.'+key+'.ip']='192.0.2.'+(i+1);
          payload['settings.shelly.'+key+'.gen']=key==='heatmat'?3:2;
          payload['settings.shelly.'+key+'.line']='ON 5:00 | OFF 17:00';
          payload['cur.shelly.'+key+'.isOn']=i%3!==2;
          payload['cur.shelly.'+key+'.meteringOnly']=key==='heatmat';
          payload['cur.shelly.'+key+'.Watt']=135.3;
          payload['cur.shelly.'+key+'.Wh']=93587;
          payload['cur.shelly.'+key+'.Cost']=36.54;
          shellyLastActivity[key]=new Date(Date.now()-60000).toISOString();
          if (!offline.includes(key)) states[key]={isOn:i%3!==2,meteringOnly:key==='heatmat',Watt:135.3,Wh:93587};
        });
        renderShellyDevices(payload,states);
      };
    `});
    const geometry = () => page.locator('#shellyDevices').evaluate(grid=>{
      const cards=[...grid.querySelectorAll(':scope > .card')];
      const rects=cards.map(c=>c.getBoundingClientRect());
      return {rows:new Set(rects.map(r=>Math.round(r.top))).size,
        widthSpread:Math.max(...rects.map(r=>r.width))-Math.min(...rects.map(r=>r.width)),
        heightSpread:Math.max(...rects.map(r=>r.height))-Math.min(...rects.map(r=>r.height)),
        overflow:grid.scrollWidth-grid.clientWidth,
        clipped:cards.some(c=>c.scrollWidth>c.clientWidth+1),
        count:cards.length};
    });
    await page.evaluate(()=>document.body.classList.add('embed'));
    for(const lang of ['de','en']){
      for(const width of [1920,1730,1440,1280,1100]){
        await page.setViewportSize({width,height:900});
        await page.evaluate(({roles,lang})=>renderTestDevices(roles,lang),{roles,lang});
        const g=await geometry();
        assert.equal(g.count,7);assert.equal(g.rows,1,`${lang} ${width}`);
        assert.ok(g.widthSpread<=1);assert.ok(g.heightSpread<=1);assert.equal(g.clipped,false);
        if(width>=1280)assert.ok(g.overflow<=1,JSON.stringify(g));
        else assert.ok(g.overflow>0,'Narrow desktop scrolls inside the Shelly grid');
        assert.equal(await page.locator('#shellyDevices [data-shelly-toggle]').count(),6);
        assert.equal(await page.locator('#shellyDevices [data-open-shelly]').count(),7);
      }
    }
    for(const width of [900,390]){
      await page.setViewportSize({width,height:900});
      assert.equal((await geometry()).rows,width===900?4:7);
    }
    await page.setViewportSize({width:1730,height:900});
    await page.evaluate(()=>document.body.classList.add('force-mobile'));
    assert.equal((await geometry()).rows,7);
    await page.evaluate(()=>document.body.classList.remove('force-mobile'));
    for(const count of [1,3,7,8]){
      const configured=[...roles,'extra'].slice(0,count);
      await page.evaluate(roles=>renderTestDevices(roles,'de'),configured);
      const g=await geometry();assert.equal(g.count,count);assert.equal(g.rows,1);assert.ok(g.widthSpread<=1);
    }
    await page.evaluate(()=>renderTestDevices([],'de'));
    assert.equal(await page.locator('#shellyDevices > .card').count(),0);
    assert.ok((await page.locator('#shellyDevices').textContent()).trim());
    await page.evaluate(roles=>renderTestDevices(roles,'de',['light','heatmat','exhaust']),roles);
    const offlineCards=page.locator('#shellyDevices .shelly-card-offline');
    assert.equal(await offlineCards.count(),3);
    for(const card of await offlineCards.all()){
      assert.match(await card.textContent(),/OFFLINE/);
      assert.match(await card.textContent(),/0\.0 W/);
      assert.equal(await card.evaluate(el=>getComputedStyle(el).borderTopColor),'rgb(100, 116, 139)');
      assert.equal(await card.locator('.status-offline').count(),1);
    }
    assert.equal(await page.locator('#shellyDevices .shelly-card-on').count(),2);
    console.log('Desktop/mobile layout and grey offline cards with zero live Watts passed');
    // Real Chart.js line geometry: both short and long missing runs, and
    // a controller outage without any rows, remain connected visually.
    const path = require('node:path');
    const source=fs.readFileSync(path.join(__dirname,'../api/app.py'),'utf8');
    function extract(name){
      const a=source.indexOf('function '+name+'('); assert.ok(a>=0);
      let i=source.indexOf('{',a)+1, depth=1;
      while(depth){depth+=(source[i]==='{')-(source[i]==='}');i++;}
      return source.slice(a,i);
    }
    const plot=await browser.newPage({viewport:{width:1000,height:500}});
    await plot.setContent('<div style="width:900px;height:300px"><canvas id="power"></canvas></div>');
    await plot.addScriptTag({path:path.join(__dirname,'../api/static/chart.umd.js')});
    await plot.addScriptTag({content:"let currentLang='de';\n"+['finiteNumber','shellyChartSeries','buildSingleChart','legendLabelsWithCurrent','chartLegendColor'].map(extract).join('\n')});
    const result=await plot.evaluate(()=>{
      const timestamps=[0,20,40,2000,2200,2400,2600].map(s=>new Date(Date.UTC(2026,0,1)+s*1000).toISOString());
      const chart=buildSingleChart('power',[],'Light W',[0,null,0,5,null,2,null],'#eab308','W',0,timestamps);
      chart.update('none');
      const meta=chart.getDatasetMeta(0);
      return {segments:meta.dataset.segments.map(s=>({start:s.start,end:s.end})), parsed:meta._parsed.map(p=>p.y),
        scaleType:chart.scales.x.type, dash:meta.dataset.options.borderDash, subtitle:chart.options.plugins.subtitle.display};
    });
    assert.deepEqual(result.parsed,[0,null,0,5,null,2,null]);
    assert.equal(result.segments.length,1);
    assert.ok(result.segments[0].start===0&&result.segments[0].end>=5);
    assert.equal(result.scaleType,'linear');
    assert.deepEqual(result.dash,[]);
    assert.equal(result.subtitle,false);
    await plot.close();
    console.log('Chart.js solid connections across all gaps, no subtitle, zero and linear time axis passed');

  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
