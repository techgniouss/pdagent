// Drives the remote viewer page in jsdom with simulated phone gestures and
// checks the input events it sends. Run by tests/test_remote_viewer.py when
// node and jsdom are installed: node tests/js/viewer_gestures.js viewer.html
const fs = require('fs');
const { JSDOM } = require('jsdom');
const html = fs.readFileSync(process.argv[2], 'utf8');
const sleep = ms => new Promise(r => setTimeout(r, ms));
let failures = 0;
function check(name, cond, extra) { if (cond) console.log('ok   ' + name); else { failures++; console.log('FAIL ' + name, extra !== undefined ? JSON.stringify(extra) : ''); } }

async function makePage() {
  const sockets = [];
  const draws = [];
  const dom = new JSDOM(html, {
    url: 'https://example.trycloudflare.com/?t=x', runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) {
      w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage: (...a) => draws.push(a) });
      w.HTMLElement.prototype.getBoundingClientRect = function(){ return {left:0, top:0, width:400, height:225, right:400, bottom:225}; };
      w.createImageBitmap = () => Promise.resolve({width:1280, height:720, close(){}});
      w.confirm = () => true;
      w.WebSocket = class { constructor(url){ this.url=url; this.sent=[]; this.readyState=0; sockets.push(this); setTimeout(()=>{ this.readyState=1; this.onopen && this.onopen(); },0);} send(d){ this.sent.push(JSON.parse(d)); } close(){ this.readyState=3; this.closed=true; setTimeout(()=>this.onclose && this.onclose(),0);} };
    }
  });
  await sleep(20);
  const w = dom.window, d = w.document;
  const input = () => sockets.find(s => s.url.endsWith('/ws/input') && !s.closed);
  const video = () => sockets.find(s => s.url.endsWith('/ws/video'));
  function touch(el, type, pts) {
    const ev = new w.Event(type, {bubbles:true, cancelable:true});
    const list = pts.map(p => ({clientX:p[0], clientY:p[1]}));
    ev.touches = type === 'touchend' || type === 'touchcancel' ? [] : list;
    ev.changedTouches = list;
    el.dispatchEvent(ev);
  }
  return {w, d, sockets, draws, input, video, touch};
}
const sentTypes = (s, from) => s.sent.slice(from).filter(m => m.type !== 'ping' && m.type !== 'config');

(async () => {
  let p = await makePage();
  let {d, touch, input} = p;
  const cv = d.getElementById('view');
  check('opens input and video sockets', p.sockets.length === 2);
  check('sends config with quality, fps and width', input().sent.some(m => m.type==='config' && m.quality===60 && m.fps===10 && m.width===1280));

  // tap → left click
  let n = input().sent.length;
  touch(cv, 'touchstart', [[100,50]]); touch(cv, 'touchend', [[100,50]]);
  let ev = sentTypes(input(), n);
  check('tap sends move then left click', ev.length===2 && ev[1].type==='click' && ev[1].button==='left' && Math.abs(ev[1].x-0.25)<0.01, ev);

  // double tap snaps to the first position
  await sleep(10);
  n = input().sent.length;
  touch(cv, 'touchstart', [[104,53]]); touch(cv, 'touchend', [[104,53]]);
  ev = sentTypes(input(), n).filter(m=>m.type==='click');
  check('second quick tap reuses the first position', ev.length===1 && Math.abs(ev[0].x-0.25)<1e-9, ev);

  // long-press release → right click
  await sleep(450);
  n = input().sent.length;
  touch(cv, 'touchstart', [[200,100]]); await sleep(500); touch(cv, 'touchend', [[200,100]]);
  ev = sentTypes(input(), n).filter(m=>m.type==='click');
  check('long-press then release right-clicks', ev.length===1 && ev[0].button==='right', ev);

  // swipe without long press, drag off → no mouse down
  n = input().sent.length;
  touch(cv, 'touchstart', [[50,50]]); touch(cv, 'touchmove', [[80,60]]); touch(cv, 'touchmove', [[120,70]]); touch(cv, 'touchend', [[120,70]]);
  ev = sentTypes(input(), n);
  check('plain swipe only moves the pointer', ev.length>0 && ev.every(m=>m.type==='move'), ev);

  // long press then move → drag
  n = input().sent.length;
  touch(cv, 'touchstart', [[50,50]]); await sleep(500); touch(cv, 'touchmove', [[90,60]]); touch(cv, 'touchmove', [[130,70]]); touch(cv, 'touchend', [[130,70]]);
  ev = sentTypes(input(), n).map(m=>m.type);
  check('long-press then move drags', ev.includes('down') && ev[ev.length-1]==='up' && !ev.includes('click'), ev);

  // two-finger vertical scroll
  n = input().sent.length;
  touch(cv, 'touchstart', [[100,50],[200,50]]);
  for (let y=55; y<=130; y+=5) touch(cv, 'touchmove', [[100,y],[200,y]]);
  touch(cv, 'touchend', []);
  ev = sentTypes(input(), n);
  const total = ev.filter(m=>m.type==='scroll').reduce((a,m)=>a+m.dy,0);
  check('two-finger swipe down scrolls up (natural) in 120 steps', total>0 && total%120===0 && ev.every(m=>m.type==='scroll' && m.dx===0), ev);

  // two-finger tap → right click
  await sleep(10);
  n = input().sent.length;
  touch(cv, 'touchstart', [[100,50],[200,50]]); touch(cv, 'touchend', []);
  ev = sentTypes(input(), n);
  check('two-finger tap right-clicks', ev.length===1 && ev[0].type==='click' && ev[0].button==='right', ev);

  // pinch zoom + redraw of the last frame
  p.video().onmessage({data:new ArrayBuffer(4)});
  await sleep(20);
  const drawsBefore = p.draws.length;
  touch(cv, 'touchstart', [[150,100],[250,100]]);
  touch(cv, 'touchmove', [[120,100],[280,100]]);
  touch(cv, 'touchmove', [[100,100],[300,100]]);
  touch(cv, 'touchend', []);
  await sleep(40);
  check('pinch zooms', d.getElementById('zoomBtn').textContent !== '1.0x', d.getElementById('zoomBtn').textContent);
  check('zoom redraws the last frame without a new one', p.draws.length > drawsBefore, [drawsBefore, p.draws.length]);
  d.getElementById('zoomBtn').click(); d.getElementById('zoomBtn').click(); d.getElementById('zoomBtn').click();

  // keyboard
  const ime = d.getElementById('ime');
  d.getElementById('kbBtn').click();
  check('keys button shows the key row', d.getElementById('keyrow').classList.contains('show'));
  const S = '\u200b\u200b';
  n = input().sent.length;
  ime.value = S + 'hi'; ime.dispatchEvent(new p.w.Event('input'));
  ime.value = S.slice(0,1); ime.dispatchEvent(new p.w.Event('input'));
  ev = sentTypes(input(), n);
  check('typing sends text and a deleted character sends backspace', ev.length===2 && ev[0].type==='text' && ev[0].text==='hi' && ev[1].key==='backspace', ev);
  check('field goes back to the sentinel', ime.value === S);
  n = input().sent.length;
  ime.dispatchEvent(new p.w.Event('compositionstart'));
  ime.value = S + 'hel'; ime.dispatchEvent(new p.w.Event('input'));
  ime.value = S + 'hello'; ime.dispatchEvent(new p.w.Event('input'));
  check('nothing is sent while a word is being composed', sentTypes(input(), n).length===0);
  ime.dispatchEvent(new p.w.Event('compositionend')); await sleep(5);
  ev = sentTypes(input(), n);
  check('the finished word is sent once', ev.length===1 && ev[0].text==='hello', ev);
  n = input().sent.length;
  const kd = new p.w.KeyboardEvent('keydown', {key:'Enter', cancelable:true}); ime.dispatchEvent(kd);
  ev = sentTypes(input(), n);
  check('Enter key is sent', ev.length===1 && ev[0].key==='enter', ev);

  // sticky modifier + typed letter
  n = input().sent.length;
  d.querySelector('[data-mod="ctrl"]').click();
  ime.value = S + 'c'; ime.dispatchEvent(new p.w.Event('input'));
  ev = sentTypes(input(), n);
  check('Ctrl then c sends Ctrl+C', ev.length===1 && ev[0].type==='hotkey' && ev[0].keys.join('+')==='ctrl+c', ev);
  check('Ctrl releases after one use', d.querySelector('[data-mod="ctrl"]').getAttribute('aria-pressed')==='false');
  n = input().sent.length;
  d.querySelector('[data-mod="shift"]').click(); d.querySelector('[data-key="right"]').click();
  ev = sentTypes(input(), n);
  check('Shift then arrow sends Shift+Right', ev.length===1 && ev[0].keys.join('+')==='shift+right', ev);
  n = input().sent.length;
  d.querySelector('[data-combo="alt+tab"]').click();
  ev = sentTypes(input(), n);
  check('Alt+Tab button', ev.length===1 && ev[0].keys.join('+')==='alt+tab', ev);

  // pong → meter and monitor button
  input().onmessage({data: JSON.stringify({type:'pong', t: p.w.performance.now()-40, stats:{frame_kb:42.3, quality:55}, monitor:1, monitors:2, screen:[1920,1080]})});
  check('second monitor shows a switch button', !d.getElementById('monBtn').hidden && d.getElementById('monBtn').textContent==='Screen 1/2');
  check('meter shows latency and frame size', /ms/.test(d.getElementById('meter').textContent) && /42 KB/.test(d.getElementById('meter').textContent), d.getElementById('meter').textContent);
  n = input().sent.length;
  d.getElementById('monBtn').click();
  check('switch asks for monitor 2', input().sent.slice(n).some(m=>m.type==='config' && m.monitor===2));

  // clipboard from PC falls back to the panel
  input().onmessage({data: JSON.stringify({type:'clipboard', ok:true, text:'from pc'})});
  await sleep(5);
  check('PC clipboard shows in the panel when the phone clipboard is blocked', d.getElementById('clipPanel').classList.contains('show') && d.getElementById('clipText').value==='from pc');
  n = input().sent.length;
  d.getElementById('clipText').value = 'to pc'; d.getElementById('clipSendBtn').click();
  ev = input().sent.slice(n);
  check('panel sends text to paste on the PC', ev.length===1 && ev[0].type==='clipboard_set' && ev[0].text==='to pc' && ev[0].paste===true, ev);

  // touchpad mode
  d.getElementById('mouseBtn').click();
  const pad = d.getElementById('padSurface');
  await sleep(450);
  n = input().sent.length;
  touch(pad, 'touchstart', [[100,100]]); touch(pad, 'touchend', [[100,100]]);
  ev = sentTypes(input(), n);
  check('touchpad tap clicks at the pointer', ev.length===1 && ev[0].type==='pointer_click' && ev[0].button==='left', ev);
  n = input().sent.length;
  touch(pad, 'touchstart', [[100,100]]); await sleep(500); touch(pad, 'touchmove', [[130,110]]); await sleep(30); touch(pad, 'touchend', [[130,110]]);
  ev = sentTypes(input(), n).map(m=>m.type + (m.x!==undefined?'@xy':''));
  check('touchpad long-press then move drags from the pointer', ev[0]==='down' && ev.includes('relmove') && ev[ev.length-1]==='up', ev);
  d.getElementById('mouseBtn').click();

  // hidden page pauses the video
  Object.defineProperty(d, 'hidden', {configurable:true, get:()=>true});
  d.dispatchEvent(new p.w.Event('visibilitychange'));
  await sleep(10);
  check('hiding the page closes the video stream', p.video().closed === true);
  const before = p.sockets.length;
  await sleep(1200);
  check('no reconnect while hidden', p.sockets.length === before, p.sockets.length - before);
  Object.defineProperty(d, 'hidden', {configurable:true, get:()=>false});
  d.dispatchEvent(new p.w.Event('visibilitychange'));
  await sleep(10);
  check('showing the page reconnects the video at once', p.sockets.filter(s=>s.url.endsWith('/ws/video')).length === 2);

  // end
  const inp = input();
  n = inp.sent.length;
  d.getElementById('endBtn').click();
  await sleep(300);
  check('end tells the PC to end the session', inp.sent.slice(n).some(m=>m.type==='end'));
  const count = p.sockets.length;
  await sleep(2500);
  check('end does not reconnect', p.sockets.length === count, p.sockets.length - count);

  console.log(failures ? failures + ' failed' : 'all passed');
  process.exit(failures ? 1 : 0);
})();
