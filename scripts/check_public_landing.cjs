/* GitHub-hosted static navigation QA only: no simulator or external page execution. */
"use strict";
const assert = require("node:assert/strict");
const {createHash} = require("node:crypto");
const {chromium} = require("playwright");
const base = process.env.LAPSIM_PUBLIC_URL;
if (!base || !/^http:\/\/127\.0\.0\.1:\d+\/$/.test(base)) throw Error("A fixed runner-local test origin is required.");
const presentationLinkName = "Open the ENME408 torque-control presentation";
const conceptSha256 = "6cfd8ed68fd5070b894b7384049af56ef95d6f544e6ba6f432e5c80b9b967154";
const archivedSha256 = "cdc30b1322b604d134cd46ea8a2b0f3ef46f1242a20ddb405e02732fdb66eccc";
const sha256 = bytes => createHash("sha256").update(bytes).digest("hex");

async function checkPresentationVideo(page, id, sourcePath, expectedDuration, play) {
  const video = page.locator("#"+id);
  assert.equal(await video.count(),1,id+" must be unique");
  const properties = await video.evaluate(element => ({
    tag:element.tagName,
    controls:element.controls,
    autoplay:element.hasAttribute("autoplay"),
    descriptionIds:(element.getAttribute("aria-describedby")||"").trim().split(/\s+/).filter(Boolean),
    source:element.querySelector('source[type="video/mp4"]')?.getAttribute("src"),
    fallback:[...element.querySelectorAll("a[href]")].map(link => link.getAttribute("href"))
  }));
  assert.equal(properties.tag,"VIDEO");
  assert.equal(properties.controls,true,id+" needs native playback controls");
  assert.equal(properties.autoplay,false,id+" must not autoplay");
  assert.equal(properties.source,sourcePath);
  assert(properties.fallback.includes(sourcePath),id+" needs a nested MP4 fallback");
  assert(properties.descriptionIds.length>0,id+" needs a text alternative");
  for (const description of properties.descriptionIds) {
    const text = page.locator("[id="+JSON.stringify(description)+"]");
    assert.equal(await text.count(),1,id+" description reference must resolve uniquely");
    assert(await text.isVisible(),id+" description must be visibly available");
    assert((await text.innerText()).trim().length>0,id+" description must not be empty");
  }
  const downloadLinks = page.locator("a[href="+JSON.stringify(sourcePath)+"][download]");
  let visibleDownload = false;
  for (let index=0;index<await downloadLinks.count();index++) {
    const link = downloadLinks.nth(index);
    if (await link.isVisible() && await link.evaluate(element => !element.closest("video"))) {
      visibleDownload = true;
    }
  }
  assert(visibleDownload,id+" needs an always-visible MP4 download");
  await page.waitForFunction(videoId => {
    const element = document.getElementById(videoId);
    return element.readyState>=1 && Number.isFinite(element.duration);
  },id,{timeout:15000});
  const duration = await video.evaluate(element => element.duration);
  assert(Math.abs(duration-expectedDuration)<0.1,id+" has unexpected duration "+duration);
  let playbackTime = null;
  if (play) {
    // These are silent media; muted playback also avoids environment-specific
    // autoplay policy interfering with the actual decoding smoke test.
    await video.evaluate(element => {element.muted=true;return element.play();});
    await page.waitForFunction(videoId => document.getElementById(videoId).currentTime>0.1,id,{timeout:15000});
    playbackTime = await video.evaluate(element => {const time=element.currentTime;element.pause();return time;});
    assert(playbackTime>0.1,id+" must actually advance playback");
  }
  return {duration,playbackTime};
}

async function checkPresentation(page, viewport) {
  await page.getByRole("link",{name:presentationLinkName,exact:true}).click();
  await page.getByRole("heading",{name:"Torque control for a Formula SAE car",level:1,exact:true}).waitFor();
  assert.equal(new URL(page.url()).pathname,"/presentation/");
  assert.equal(await page.locator("h1").count(),1);
  assert.equal(await page.locator('link[rel="canonical"]').getAttribute("href"),"https://lucaskazaki.github.io/lapsim/presentation/");
  assert.equal(await page.getByRole("link",{name:"Back to LapSim project overview",exact:true}).getAttribute("href"),"../");
  const skip = page.locator('a.skip[href="#main-content"]');
  assert.equal(await skip.count(),1);
  assert.equal(await page.locator("main#main-content").count(),1);
  await skip.focus();
  assert(await skip.evaluate(element => document.activeElement===element && element.getBoundingClientRect().top>=0 && element.getBoundingClientRect().bottom<=innerHeight));
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => location.hash==="#main-content");
  assert.equal(new URL(page.url()).hash,"#main-content");
  const copy = await page.locator("main").innerText();
  assert.match(copy,/matched[\s\S]{0,120}skidpad|skidpad[\s\S]{0,120}matched/i);
  assert.match(copy,/proposed|planned/i);
  assert.match(copy,/not (?:yet )?(?:been )?run or accepted/i);
  assert.match(copy,/October 2026/i);
  assert.match(copy,/historical|archived/i);
  const imageChecks = await page.evaluate(() => {
    const ids = [...document.querySelectorAll("[id]")].map(element => element.id);
    return {
      duplicateIds:ids.filter((id,index) => ids.indexOf(id)!==index),
      diagrams:[...document.querySelectorAll("svg:not([aria-hidden='true'])")].map(svg => {
        const title = svg.querySelector("title"), desc = svg.querySelector("desc");
        const labels = (svg.getAttribute("aria-labelledby")||"").split(/\s+/);
        const descriptions = (svg.getAttribute("aria-describedby")||"").split(/\s+/);
        return {
          role:svg.getAttribute("role"), titleId:title?.id, descId:desc?.id,
          title:(title?.textContent||"").trim(), description:(desc?.textContent||"").trim(),
          titleLinked:labels.includes(title?.id), descriptionLinked:labels.includes(desc?.id)||descriptions.includes(desc?.id),
          viewBox:svg.hasAttribute("viewBox")
        };
      })
    };
  });
  assert.deepEqual(imageChecks.duplicateIds,[],"Presentation IDs must be unique");
  assert(imageChecks.diagrams.length>=3,"Presentation requires three informative diagrams");
  for (const diagram of imageChecks.diagrams) {
    assert.equal(diagram.role,"img");
    assert(diagram.titleId && diagram.descId && diagram.titleId!==diagram.descId);
    assert(diagram.title && diagram.description && diagram.titleLinked && diagram.descriptionLinked);
    assert(diagram.viewBox,"Diagram must have responsive SVG coordinates");
  }
  assert.equal(await page.locator("video").count(),2);
  const media = {
    concept:await checkPresentationVideo(page,"concept-video","assets/torque-concept.mp4",9,viewport.width===1440),
    archived:await checkPresentationVideo(page,"replay-video","../tournament/tournament-r11-stable.mp4",42,viewport.width===1440)
  };
  assert(!(await page.evaluate(() => document.documentElement.scrollWidth>innerWidth+1)),"Presentation overflows viewport "+viewport.width);
  await page.screenshot({path:`/tmp/lapsim-public-presentation-${viewport.width}.png`,fullPage:true});
  await page.getByRole("link",{name:"Back to LapSim project overview",exact:true}).click();
  await page.getByRole("heading",{name:"LapSim",exact:true}).waitFor();
  assert.equal(new URL(page.url()).pathname,"/");
  return {width:viewport.width,diagrams:imageChecks.diagrams.length,media};
}

(async () => {
  const browser = await chromium.launch({headless:true,executablePath:process.env.LAPSIM_BROWSER_PATH});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:1000},reducedMotion:"reduce"});
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    const presentationChecks = [];
    for (const viewport of [{width:1440,height:1000},{width:390,height:844},{width:320,height:720}]) {
      await page.setViewportSize(viewport);
      await page.goto(base);
      await page.getByRole("heading",{name:"LapSim",exact:true}).waitFor();
      assert.equal(new URL(page.url()).pathname,"/");
      assert.equal(await page.locator('link[rel="canonical"]').getAttribute("href"),"https://lucaskazaki.github.io/lapsim/");
      for (const [name,href] of [
        ["Open the interactive map","docs/simulator_flowchart/"],
        ["Open historical R11 replay","tournament/"],
        ["Watch historical R11 ghost video","tournament/video.html"],
        [presentationLinkName,"presentation/"]
      ]) assert.equal(await page.getByRole("link",{name,exact:true}).getAttribute("href"),href);
      assert(await page.getByText("Historical R11 · 26 October 2026",{exact:true}).isVisible());
      assert(await page.getByText("Source only",{exact:true}).isVisible());
      assert(!(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1)));
      await page.screenshot({path:`/tmp/lapsim-public-landing-${viewport.width}.png`,fullPage:true});
      presentationChecks.push(await checkPresentation(page,viewport));
    }
    const response = await page.request.get(base+"public-site.json");
    assert.equal(response.status(),200);
    const manifest = await response.json();
    assert.equal(manifest.referencedPublicSourceCommit,"6d6f355221c66047a83003ff6ccc8ccc63467c75");
    assert.equal(manifest.copyRefresh.maintainedPresentationSourceCommit,"4727ae6f65791f6a58c07f2aa075219d90e8e9cf");
    assert.equal(manifest.historicalReplay.mediaChanged,false);
    assert.equal(manifest.historicalReplay.newNumericalResultsIncluded,false);
    assert.equal(manifest.historicalReplay.date,"2026-10-26");
    assert.equal(manifest.historicalReplay.path,"tournament/");
    assert.equal(manifest.historicalReplay.video,"tournament/video.html");
    assert.equal(manifest.historicalReplay.presentationSourceCommit,"6d6f355221c66047a83003ff6ccc8ccc63467c75");
    assert.equal(manifest.retainedMapAndReplayBaseCommit,"d521dd5282c20c31a6a964ea4d88e4b34a004974");
    assert.equal(manifest.newSimulationResultsIncluded,false);
    assert.equal(manifest.presentation.path,"presentation/");
    assert.equal(manifest.presentation.title,"Torque control for a Formula SAE car");
    assert.equal(manifest.presentation.privateDeckLinkIncluded,false);
    assert.equal(manifest.presentation.newSimulationResultsIncluded,false);
    assert.equal(manifest.presentation.nextExperimentStatus,"planned; not run or accepted");
    const concept = manifest.presentation.conceptAnimation;
    assert.equal(concept.path,"presentation/assets/torque-concept.mp4");
    assert.equal(concept.durationSeconds,9);
    assert.equal(concept.sha256,conceptSha256);
    assert.match(concept.scope,/schematic.*not measured data or a simulation result/i);
    const archived = manifest.presentation.archivedReplay;
    assert.equal(archived.path,"tournament/tournament-r11-stable.mp4");
    assert.equal(archived.date,"2026-10-26");
    assert.equal(archived.sha256,archivedSha256);
    assert.equal(archived.mediaChanged,false);
    for (const [path,digest] of [[concept.path,conceptSha256],[archived.path,archivedSha256]]) {
      const media = await page.request.get(base+path);
      assert.equal(media.status(),200);
      assert.match(media.headers()["content-type"],/^video\/mp4/i);
      assert.equal(sha256(await media.body()),digest,path+" bytes differ from reviewed media");
    }
    await page.setViewportSize({width:390,height:844});
    await page.goto(base+"?review=public#lapsim");
    await page.waitForFunction(() => window.LAPSIM_FLOWCHART?.totalNodeCount > 0);
    assert.equal(new URL(page.url()).pathname,"/docs/simulator_flowchart/");
    assert.equal(new URL(page.url()).search,"?review=public");
    assert.equal(new URL(page.url()).hash,"#lapsim");
    await page.getByRole("link",{name:"Historical R11 replay",exact:true}).waitFor();
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({scope:"static landing/map navigation and ENME408 presentation",browser:browser.version(),viewports:[1440,390,320],legacyFragmentPreserved:true,presentationChecks,conceptSha256,archivedSha256,errors}));
  } finally { await browser.close(); }
})().catch(error => {console.error(error);process.exitCode=1;});
