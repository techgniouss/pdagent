// Drives the remote viewer page in jsdom with simulated phone gestures and
// checks the input events it sends. Run by tests/test_remote_viewer.py when
// node and jsdom are installed: node tests/js/viewer_gestures.js viewer.html
const fs = require('fs');
const { JSDOM } = require('jsdom');
const html = fs.readFileSync(process.argv[2], 'utf8');
const sleep = ms => new Promise(r => setTimeout(r, ms));
let failures = 0;
function check(name, cond, extra) { if (cond) console.log('ok   ' + name); else { failures++; console.log('FAIL ' + name, extra !== undefined ? JSON.stringify(extra) : ''); } }

async function makePage(state) {
  const sockets = [];
  const draws = [];
  const fetches = [];
  const dom = new JSDOM(html, {
    url: 'https://example.trycloudflare.com/?t=x', runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) {
      w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage: (...a) => draws.push(a) });
      w.HTMLElement.prototype.getBoundingClientRect = function(){ return {left:0, top:0, width:400, height:225, right:400, bottom:225}; };
      w.createImageBitmap = () => Promise.resolve({width:1280, height:720, close(){}});
      w.confirm = () => true;
      w.fetch = (url, opts) => {
        fetches.push([url, opts || {}]);
        if (url === '/state') {
          if (state === 'down') return Promise.reject(new Error('offline'));
          return Promise.resolve({ok: state !== 401, status: state || 200, json: () => Promise.resolve({ok:true})});
        }
        let body = {ok:true, message:'Sent'};
        if (String(url).startsWith('/files')) body = {ok:true, path:'C:\\work', parent:'', dirs:[{name:'sub', path:'C:\\work\\sub'}], files:[{name:'a.txt', path:'C:\\work\\a.txt', size:10, blocked:false}, {name:'x.exe', path:'C:\\work\\x.exe', size:5, blocked:true}]};
        return Promise.resolve({json: () => Promise.resolve(body)});
      };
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
  return {w, d, sockets, draws, fetches, input, video, touch};
}
const sentTypes = (s, from) => s.sent.slice(from).filter(m => m.type !== 'ping' && m.type !== 'config');

(async () => {
  let p = await makePage();
  let {d, touch, input} = p;
  const cv = d.getElementById('view');
  check('opens input and video sockets', p.sockets.length === 2);
  check('leaves quality, fps and width to the PC until the phone chooses', !input().sent.some(m => m.type==='config'));
  const fpsSel = d.getElementById('fpsSel');
  fpsSel.value = '20'; fpsSel.dispatchEvent(new p.w.Event('change')); await sleep(230);
  check('sends only the setting that was changed', input().sent.filter(m => m.type==='config').every(m => m.fps===20 && m.quality===undefined && m.width===undefined) && input().sent.some(m => m.type==='config'));

  // desktop mouse: a drag that ends outside the picture still lets go
  let m0 = input().sent.length;
  const mdown = new p.w.MouseEvent('mousedown', {clientX:100, clientY:50, bubbles:true, cancelable:true});
  cv.dispatchEvent(mdown);
  d.getElementById('toolbar').dispatchEvent(new p.w.MouseEvent('mouseup', {clientX:10, clientY:220, bubbles:true}));
  let mev = sentTypes(input(), m0).map(m => m.type);
  check('releasing outside the picture releases the button', mev[0]==='down' && mev[mev.length-1]==='up', mev);
  check('clicking the picture keeps the keyboard field focused', mdown.defaultPrevented);

  // the files panel keeps its list when only part of a folder is shown
  const realFetch = p.w.fetch;
  p.w.fetch = () => Promise.resolve({json: () => Promise.resolve({ok:true, path:'C:\\work', parent:'', roots:['C:\\work','D:\\more'], dirs:[], files:[{name:'a.txt', path:'C:\\work\\a.txt', size:1}], more:true})});
  d.getElementById('filesBtn').click(); await sleep(10);
  let flist = d.getElementById('filesList').textContent;
  check('a cut list keeps its files and says so', flist.includes('a.txt') && flist.includes('Only the first items'), flist);
  check('other approved folders are offered at the top', flist.includes('D:\\more') , flist);
  d.getElementById('filesBtn').click();
  p.w.fetch = realFetch;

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
  {
    let k0 = input().sent.length;
    d.querySelector('[data-mod="shift"]').click();
    ime.value = S + 'a'; ime.dispatchEvent(new p.w.Event('input'));
    let kv = sentTypes(input(), k0);
    check('sticky Shift types a capital', kv.length===1 && kv[0].type==='text' && kv[0].text==='A', kv);
    k0 = input().sent.length;
    ime.dispatchEvent(new p.w.KeyboardEvent('keydown', {key:'Tab', shiftKey:true, cancelable:true}));
    kv = sentTypes(input(), k0);
    check('a real Shift+Tab stays Shift+Tab', kv.length===1 && kv[0].type==='hotkey' && kv[0].keys.join('+')==='shift+tab', kv);
    k0 = input().sent.length;
    ime.dispatchEvent(new p.w.KeyboardEvent('keydown', {key:'@', ctrlKey:true, altKey:true, modifierAltGraph:true, cancelable:true}));
    check('AltGr characters are left to the field', sentTypes(input(), k0).length===0);
  }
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

  // a frame with only the changed parts paints them where they belong
  function patch(width, height, x, y) {
    const buf = new ArrayBuffer(10 + 12 + 4), v = new DataView(buf);
    [80, 68, 84, 49].forEach((b, i) => v.setUint8(i, b));
    v.setUint16(4, 1); v.setUint16(6, width); v.setUint16(8, height);
    v.setUint16(10, x); v.setUint16(12, y); v.setUint16(14, 64); v.setUint16(16, 64); v.setUint32(18, 4);
    return buf;
  }
  p.draws.length = 0;
  p.video().onmessage({data: patch(1280, 720, 64, 128)});
  await sleep(30);
  check('changed part is painted at its place', p.draws.some(a => a.length === 3 && a[1] === 64 && a[2] === 128), p.draws.map(a => a.length));
  n = input().sent.length;
  p.video().onmessage({data: patch(100, 50, 0, 0)});
  await sleep(30);
  check('a part for another picture size asks for a whole picture', input().sent.slice(n).some(m => m.type === 'keyframe'));

  // apps
  n = input().sent.length;
  d.getElementById('appsBtn').click();
  check('apps panel asks the PC for its apps', input().sent.slice(n).some(m => m.type === 'windows') && d.getElementById('appsPanel').classList.contains('show'));
  input().onmessage({data: JSON.stringify({type:'windows', items:[{id:42, title:'<b>Mail</b>', active:false, minimized:true}]})});
  const appButton = d.querySelector('#appsList button');
  check('app titles are shown as text', appButton && appButton.textContent.indexOf('<b>Mail</b>') === 0 && !d.querySelector('#appsList b'));
  n = input().sent.length;
  appButton.click();
  check('tapping an app switches to it', input().sent.slice(n).some(m => m.type === 'focus_window' && m.id === 42));
  n = input().sent.length;
  d.getElementById('appsBtn').click(); d.getElementById('appViewBtn').click();
  check('window view is asked for', input().sent.slice(n).some(m => m.type === 'config' && m.window === true));
  input().onmessage({data: JSON.stringify({type:'pong', t:1, stats:{}, monitor:1, monitors:1, screen:[800,600], view:'window', title:'Notepad', blocked:{reason:'admin', app:'regedit.exe'}})});
  check('window view shows the app name', d.getElementById('viewTitle').textContent === 'Notepad' && !d.getElementById('viewTitle').hidden);
  check('a warning shows when Windows ignores taps', d.getElementById('blocked').classList.contains('show') && /regedit\.exe/.test(d.getElementById('blocked').textContent));
  input().onmessage({data: JSON.stringify({type:'pong', t:1, stats:{}, monitor:1, monitors:1, screen:[800,600], view:'screen', blocked:null})});
  check('the warning goes away', !d.getElementById('blocked').classList.contains('show') && d.getElementById('viewTitle').hidden);
  d.getElementById('appsCloseBtn').click();

  // files
  d.getElementById('filesBtn').click();
  await sleep(20);
  const fileButtons = Array.from(d.querySelectorAll('#filesList button'));
  check('files panel lists folders and files', fileButtons.length === 3 && /sub/.test(fileButtons[0].textContent) && p.fetches[0][0].startsWith('/files?path='), fileButtons.map(b => b.textContent));
  fileButtons[1].click();
  check('tapping a file offers download or send', d.getElementById('fileActions').classList.contains('show'));
  d.getElementById('fileChatBtn').click();
  await sleep(10);
  const sendCall = p.fetches.find(f => f[0] === '/sendfile');
  check('send to chat posts the file path', sendCall && JSON.parse(sendCall[1].body).path === 'C:\\work\\a.txt' && sendCall[1].method === 'POST');
  fileButtons[2].click();
  check('programs are not offered for download', !d.getElementById('fileActions').classList.contains('show'));
  d.getElementById('filesCloseBtn').click();

  // sound without a sound-capable browser
  d.getElementById('soundBtn').click();
  check('sound button explains when the browser cannot play sound', /sound/i.test(d.getElementById('statusText').textContent) && p.sockets.every(s => !s.url.endsWith('/ws/audio')));

  // more keys
  n = input().sent.length;
  d.querySelector('[data-combo="ctrl+shift+esc"]').click(); d.querySelector('[data-key="f12"]').click();
  ev = sentTypes(input(), n);
  check('Task Manager and F12 keys', ev.length === 2 && ev[0].keys.join('+') === 'ctrl+shift+esc' && ev[1].key === 'f12', ev);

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

  // no picture: the page says why instead of staying black
  const shown = pg => pg.d.getElementById('problem').className === 'show' ? pg.d.getElementById('problem').textContent : '';
  const conn = pg => pg.d.getElementById('conn').textContent;
  const jpeg = pg => { const b = new pg.w.ArrayBuffer(8); new pg.w.Uint8Array(b).set([255, 216, 255, 224]); return b; };
  p = await makePage();
  check('an open connection without a picture is not called live', conn(p) === 'waiting for picture', conn(p));
  p.video().onmessage({data: JSON.stringify({type:'problem', message:'The PC is locked'})});
  check('the PC\'s reason is shown', shown(p) === 'The PC is locked' && conn(p) === 'no picture', [shown(p), conn(p)]);
  p.video().onmessage({data: JSON.stringify({type:'problem', message:''})});
  p.video().onmessage({data: jpeg(p)});
  await sleep(20);
  check('a picture clears it and reads live', shown(p) === '' && conn(p) === 'live', [shown(p), conn(p)]);

  const [lost, down, slow] = await Promise.all([makePage(401), makePage('down'), makePage()]);
  await sleep(6300);
  check('a dropped sign-in is explained', /sign-in/.test(shown(lost)) && /New link/.test(shown(lost)), shown(lost));
  check('a PC that is gone is explained', /Can't reach your PC/.test(shown(down)), shown(down));
  check('a slow first picture is explained', /Waiting for its first picture/.test(shown(slow)), shown(slow));
  slow.video().onmessage({data: jpeg(slow)});
  await sleep(20);
  check('that note goes when the picture comes', shown(slow) === '', shown(slow));
  slow.w.onerror('late');
  check('a late script error does not cover a working picture', shown(slow) === '', shown(slow));
  down.w.onerror('x is not a function');
  check('a script the browser cannot run is explained', /could not run the viewer/.test(shown(down)), shown(down));

  console.log(failures ? failures + ' failed' : 'all passed');
  process.exit(failures ? 1 : 0);
})();
