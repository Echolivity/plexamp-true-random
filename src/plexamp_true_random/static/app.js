const $=s=>document.querySelector(s);
const statusEl=$('#status'),pinbox=$('#pinbox'),serversEl=$('#servers');
const connectBtn=$('#connect'),disconnectBtn=$('#disconnect'),refreshBtn=$('#refresh');
let pollTimer=null;

async function api(path,opts={}){
  const r=await fetch(path,{...opts,headers:{'Content-Type':'application/json',...(opts.headers||{})}});
  let d={};
  try{d=await r.json()}catch{}
  if(!r.ok)throw new Error(d.detail||('Request failed ('+r.status+')'));
  return d;
}
function say(text,tone='idle'){statusEl.textContent=text;statusEl.dataset.tone=tone}
function plural(n,one,many){return n+' '+(n===1?one:many)}
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
function stopPolling(){if(pollTimer){clearInterval(pollTimer);pollTimer=null}}
function setConnected(on){
  connectBtn.textContent=on?'Reconnect':'Connect to Plex';
  disconnectBtn.hidden=!on;refreshBtn.hidden=!on;
  $('#step-connect').classList.toggle('done',on);
}
function resetServers(){serversEl.className='empty';serversEl.textContent='Connect to Plex to see your servers.'}

function renderServers(servers){
  serversEl.replaceChildren();serversEl.className='';
  if(!servers.length){serversEl.className='empty';serversEl.textContent='No Plex Media Servers were found for this account.';return}
  servers.forEach(server=>{
    const row=el('div','server'),head=el('div','server-head'),info=el('div');
    const local=server.connections.filter(c=>c.local).length;
    info.append(el('strong',null,server.name),
      el('small',null,plural(server.connections.length,'connection','connections')+(local?' · '+local+' local':'')));
    const btn=el('button','secondary','Find music libraries');btn.dataset.lock='';
    const result=el('div','result');result.setAttribute('aria-live','polite');
    btn.onclick=async()=>{
      btn.disabled=true;result.className='result';result.textContent='Trying connections…';
      try{
        const data=await api('/api/plex/libraries/'+encodeURIComponent(server.machine_identifier));
        result.replaceChildren(el('p','via','Connected via '+data.connection));
        if(!data.libraries.length){result.append(el('p',null,'No music libraries on this server.'))}
        else{const ul=el('ul','libs');data.libraries.forEach(l=>ul.append(libraryItem(server,l)));result.append(ul)}
      }catch(e){result.className='result error';result.textContent=e.message}
      finally{btn.disabled=false}
    };
    head.append(info,btn);row.append(head,result);serversEl.append(row);
  });
}

const STAGES={starting:'Starting',connecting:'Connecting to your server',loading:'Loading tracks',
  shuffling:'Shuffling',creating:'Adding tracks to Plex',verifying:'Checking the order in Plex'};
function fmt(n){return Number(n).toLocaleString()}
function sleep(ms){return new Promise(r=>setTimeout(r,ms))}
function lockControls(on){
  document.querySelectorAll('[data-lock]').forEach(b=>{b.disabled=on});
  disconnectBtn.disabled=on;connectBtn.disabled=on;refreshBtn.disabled=on;
}
function describeJob(j){
  const label=STAGES[j.stage]||j.stage;
  if(j.stage==='loading'&&j.done)return label+'… '+fmt(j.done)+' so far';
  if((j.stage==='creating'||j.stage==='verifying')&&j.total)return label+'… '+fmt(j.done)+' of '+fmt(j.total);
  return label+'…';
}
async function watchJob(id,bar,msg){
  for(;;){
    const j=await api('/api/plex/playlists/jobs/'+encodeURIComponent(id));
    if(j.status==='done'){
      bar.hidden=true;msg.className='job ok';
      msg.textContent='Created “'+j.title+'” with '+fmt(j.track_count)+' tracks in verified random order. Find it under Playlists in Plexamp.';
      return true;
    }
    if(j.status==='failed'){bar.hidden=true;msg.className='job error';msg.textContent=j.error||'Playlist creation failed.';return}
    msg.textContent=describeJob(j);
    if((j.stage==='creating'||j.stage==='verifying')&&j.total){bar.max=j.total;bar.value=j.done}else{bar.removeAttribute('value')}
    await sleep(1000);
  }
}
function libraryItem(server,lib){
  const li=el('li','lib'),row=el('div','lib-row');
  const open=el('button','secondary small','Create shuffled playlist');open.dataset.lock='';
  row.append(el('span','lib-name',lib.title),open);
  const panel=el('div','create');panel.hidden=true;
  const label=el('label',null,'Playlist name'),input=el('input');
  input.type='text';input.maxLength=200;
  input.value='True Random · '+lib.title+' · '+new Date().toLocaleDateString();
  label.append(input);
  const go=el('button',null,'Create playlist'),cancel=el('button','ghost','Cancel'),acts=el('div','actions');
  acts.append(go,cancel);
  const bar=el('progress');bar.hidden=true;
  const msg=el('p','job');msg.setAttribute('aria-live','polite');
  panel.append(label,acts,bar,msg);
  open.onclick=()=>{panel.hidden=false;open.hidden=true;input.focus();input.select()};
  cancel.onclick=()=>{panel.hidden=true;open.hidden=false;go.hidden=false;cancel.textContent='Cancel';msg.textContent=''};
  go.onclick=async()=>{
    lockControls(true);go.disabled=true;cancel.hidden=true;input.disabled=true;
    msg.className='job';msg.textContent='Starting…';bar.hidden=false;bar.removeAttribute('value');
    try{
      const job=await api('/api/plex/playlists',{method:'POST',body:JSON.stringify(
        {machine_identifier:server.machine_identifier,library_key:lib.key,title:input.value})});
      if(await watchJob(job.job_id,bar,msg)){go.hidden=true;cancel.textContent='Close'}
    }catch(e){bar.hidden=true;msg.className='job error';msg.textContent=e.message}
    finally{lockControls(false);go.disabled=false;cancel.hidden=false;input.disabled=false}
  };
  li.append(row,panel);
  return li;
}

async function reattachJob(){
  let active;
  try{active=(await api('/api/plex/playlists/active')).job}catch{return}
  if(!active)return;
  const box=$('#activejob'),bar=$('#activejob-bar'),msg=$('#activejob-msg');
  $('#activejob-title').textContent='Creating “'+active.title+'”';
  box.hidden=false;bar.hidden=false;msg.className='job';msg.textContent=describeJob(active);
  lockControls(true);
  try{await watchJob(active.job_id,bar,msg)}
  catch(e){bar.hidden=true;msg.className='job error';msg.textContent=e.message}
  finally{lockControls(false)}
}

async function loadServers(){
  try{
    const d=await api('/api/plex/servers');
    if(d.connected){setConnected(true);say('Plex account connected.','ok');renderServers(d.servers||[]);reattachJob()}
    else{setConnected(false);say('Sign in with your Plex account to continue.')}
  }catch(e){say('Couldn’t load your saved Plex sign-in: '+e.message,'error')}
}

connectBtn.onclick=async()=>{
  stopPolling();connectBtn.disabled=true;
  try{
    say('Creating a secure Plex sign-in request…','busy');
    const d=await api('/api/plex/connect',{method:'POST'});
    $('#pin').textContent=d.code;$('#authorize').href=d.auth_url;pinbox.hidden=false;
    say('Waiting for you to approve in Plex…','busy');
    pollTimer=setInterval(async()=>{
      try{
        const p=await api('/api/plex/pin/'+d.pin_id);
        if(p.status==='connected'){stopPolling();pinbox.hidden=true;setConnected(true);say('Plex account connected.','ok');renderServers(p.servers||[])}
      }catch(e){stopPolling();pinbox.hidden=true;say(e.message,'error')}
    },2500);
  }catch(e){say(e.message,'error')}
  finally{connectBtn.disabled=false}
};

disconnectBtn.onclick=async()=>{
  if(!confirm('Disconnect from Plex? Your saved Plex sign-in will be removed from this computer.'))return;
  stopPolling();disconnectBtn.disabled=true;
  try{
    await api('/api/plex/disconnect',{method:'POST'});
    pinbox.hidden=true;setConnected(false);resetServers();
    say('Disconnected. Your Plex sign-in was removed from this computer.');
  }catch(e){say(e.message,'error')}
  finally{disconnectBtn.disabled=false}
};

refreshBtn.onclick=async()=>{
  refreshBtn.disabled=true;say('Refreshing your servers…','busy');
  await loadServers();refreshBtn.disabled=false;
};

loadServers();
