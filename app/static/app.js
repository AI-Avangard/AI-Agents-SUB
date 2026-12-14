const $=s=>document.querySelector(s);let me=null,projects=[],activeProject=null,personalChatId=null,projectChatId=null;
async function api(url,opts={}){const r=await fetch(url,{credentials:'same-origin',...opts,headers:{...(opts.body instanceof FormData?{}:{'Content-Type':'application/json'}),...(opts.headers||{})}});let d={};try{d=await r.json()}catch{}if(!r.ok)throw Error(d.detail||`Ошибка ${r.status}`);return d}
function toast(t){const x=$('#toast');x.textContent=t;x.classList.add('show');setTimeout(()=>x.classList.remove('show'),2600)}
function show(view){document.querySelectorAll('.view').forEach(x=>x.classList.add('hidden'));$('#'+view+'View').classList.remove('hidden');document.querySelectorAll('.nav').forEach(x=>x.classList.toggle('active',x.dataset.view===view));const titles={dashboard:'Обзор',projects:'Мои проекты',personal:'Личный AI-чат',knowledge:'База знаний',project:'Проект'};$('#pageTitle').textContent=titles[view]||'ARCH AI'}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function renderProjects(target,list){$(target).innerHTML=list.length?list.map(p=>`<button class="project-card" data-project="${p.id}"><div class="project-icon">▣</div><b>${esc(p.name)}</b><p>${esc(p.description||'Рабочее пространство проекта')}</p><small>${p.my_role==='owner'?'Владелец':'Участник'} · ${esc(p.owner_name||'ARCH')}</small></button>`).join(''):'<p class="muted">Пока нет проектов. Создайте первый проект или попросите коллегу добавить вас.</p>';$(target).querySelectorAll('[data-project]').forEach(b=>b.onclick=()=>openProject(+b.dataset.project))}
async function loadProjects(){projects=await api('/api/projects');$('#projectCount').textContent=projects.length;renderProjects('#recentProjects',projects.slice(0,4));renderProjects('#allProjects',projects)}

async function loadDevTeamStatus(id){
  const state=$('#devTeamState');
  const info=$('#devTeamInfo');
  if(!id){state.textContent='\u041f\u0440\u043e\u0435\u043a\u0442 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043d';info.textContent='';return}
  state.textContent='\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430 \u0441\u043e\u0435\u0434\u0438\u043d\u0435\u043d\u0438\u044f...';
  state.className='dev-team-state';
  info.textContent='\u041f\u0440\u043e\u0432\u0435\u0440\u044f\u0435\u0442\u0441\u044f \u0432\u043e\u0437\u043c\u043e\u0436\u043d\u043e\u0441\u0442\u044c \u043f\u043e\u0434\u043a\u043b\u044e\u0447\u0435\u043d\u0438\u044f \u043f\u0440\u043e\u0435\u043a\u0442\u0430 ARCH.';
  try{
    const d=await api(`/api/projects/${id}/dev-team/status`);
    if(d.ready===true){
      state.textContent='\u041f\u043e\u0434\u043a\u043b\u044e\u0447\u0435\u043d\u043e \u00b7 READY';
      state.className='dev-team-state ready';
      info.textContent=`\u0421\u0435\u0440\u0432\u0438\u0441 DEV TEAM \u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d. \u041c\u043e\u0434\u0435\u043b\u044c: ${d.model||'\u043d\u0435 \u0443\u043a\u0430\u0437\u0430\u043d\u0430'}.`;
    }else{
      state.textContent='\u0421\u0435\u0440\u0432\u0438\u0441 \u043d\u0435 \u0433\u043e\u0442\u043e\u0432';
      state.className='dev-team-state unavailable';
      info.textContent='DEV TEAM \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d, \u043d\u043e \u043c\u043e\u0436\u0435\u0442 \u0431\u044b\u0442\u044c \u043d\u0435 \u0437\u0430\u043f\u0443\u0449\u0435\u043d \u0438\u043b\u0438 \u043d\u0435 \u0433\u043e\u0442\u043e\u0432';
    }
  }catch(e){
    state.textContent='\u041e\u0448\u0438\u0431\u043a\u0430';
    state.className='dev-team-state unavailable';
    info.textContent=e.message||'\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u043f\u043e\u043b\u0443\u0447\u0438\u0442\u044c \u0441\u0442\u0430\u0442\u0443\u0441 DEV TEAM.';
  }
}
function openModal(){$('#modal').classList.remove('hidden')}
async function openProject(id){activeProject=id;const d=await api(`/api/projects/${id}`);$('#projectName').textContent=d.project.name;$('#projectDescription').textContent=d.project.description||'Совместное рабочее пространство';$('#projectRole').textContent=d.project.owner_id===me.id?'Владелец':'Участник';renderFiles(d.files);renderMembers(d.members,d.project.owner_id);const chat=await api(`/api/projects/${id}/chat`);projectChatId=chat.id;renderMessages('#projectMessages',chat.messages);setProjectTab('chat');show('project');loadDevTeamStatus(id)}
function renderMessages(sel,msgs){$(sel).innerHTML=msgs.map(m=>`<div class="message ${m.role==='user'?'user':'assistant'}"><div class="who">${m.role==='user'?esc(m.display_name||'Вы'):'ARCH AI'}</div>${esc(m.content)}</div>`).join('');$(sel).scrollTop=$(sel).scrollHeight}
function renderFiles(files){$('#fileList').innerHTML=files.length?files.map(f=>`<div class="file-row"><div>▤ <b>${esc(f.original_name)}</b><small>${(f.size/1024).toFixed(1)} KB · ${esc(f.uploader)}</small></div><a href="/api/projects/${activeProject}/files/${f.id}" target="_blank">Скачать ↓</a></div>`).join(''):'<p class="muted">Файлов пока нет. Загрузите первый документ.</p>'}
function renderMembers(members,owner){$('#memberList').innerHTML=members.map(m=>`<div class="member-row"><div><b>${esc(m.display_name)}</b><small>@${esc(m.username)}</small></div><span class="role-pill">${m.id===owner?'Владелец':'Участник'}</span></div>`).join('')}
function setProjectTab(tab){document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('active',x.dataset.tab===tab));['chat','files','team'].forEach(t=>$('#project'+t[0].toUpperCase()+t.slice(1)+'Tab').classList.toggle('hidden',t!==tab))}
async function loadPersonal(){const d=await api('/api/chats/personal');personalChatId=d.id;renderMessages('#personalMessages',d.messages)}
async function send(form,endpoint,container,refresh){const input=form.elements.content,content=input.value.trim();if(!content)return;input.value='';const btn=form.querySelector('button');btn.disabled=true;btn.textContent='Думаю…';try{await api(endpoint,{method:'POST',body:JSON.stringify({content})});await refresh();}catch(e){toast(e.message);input.value=content}finally{btn.disabled=false;btn.textContent='Отправить ↑'}}

async function loadKnowledge(){
  try{
    const [st,pub]=await Promise.all([api('/api/knowledge/status'),api('/api/knowledge/published')]);
    $('#kbStatus').textContent=`База: ${st.database} · Worker: ${st.worker_alive?'работает':'остановлен'} · Ollama: ${st.ollama?'доступна':'недоступна'} · Qdrant: ${st.qdrant?'доступен':'недоступен'} · Опубликовано: ${pub.total}`;
    $('#kbPublished').innerHTML=pub.items.length?pub.items.map(k=>`<div class="kb-item"><b>${esc(k.claim)}</b><p>${esc(k.quote)}</p><small>${esc(k.document_title||'Документ')} · ${esc(k.source_name||'Источник')}</small></div>`).join(''):'<p class="muted">Опубликованных знаний пока нет.</p>';
    if(me.role==='admin'){
      const [jobsData,stage]=await Promise.all([api('/api/knowledge/jobs?limit=8'),api('/api/knowledge/staging?limit=30')]);
      $('#kbJobs').innerHTML=jobsData.items.length?jobsData.items.map(j=>`<div class="kb-row"><b>Задание #${j.id}</b><span>${esc(j.type)} · ${esc(j.status)}</span>${j.error?`<small>${esc(j.error)}</small>`:''}</div>`).join(''):'<p class="muted">Заданий пока нет.</p>';
      $('#kbStaging').innerHTML=stage.items.length?stage.items.map(k=>`<div class="kb-item"><b>${esc(k.claim)}</b><p>${esc(k.quote)}</p><small>${esc(k.document_title||'Документ')} · статус: ${esc(k.status)}</small><div class="kb-actions">${k.status==='passed'?`<button class="primary" data-publish="${k.id}">Опубликовать</button>`:''}<button class="kb-reject" data-reject="${k.id}">Отклонить</button></div></div>`).join(''):'<p class="muted">Нет знаний, ожидающих решения.</p>';
      $('#kbStaging').querySelectorAll('[data-publish]').forEach(b=>b.onclick=async()=>{try{await api(`/api/knowledge/items/${b.dataset.publish}/publish`,{method:'POST'});toast('Знание опубликовано');await loadKnowledge()}catch(e){toast(e.message)}});
      $('#kbStaging').querySelectorAll('[data-reject]').forEach(b=>b.onclick=async()=>{const reason=prompt('Причина отклонения (необязательно):')||'';try{await api(`/api/knowledge/items/${b.dataset.reject}/reject?reason=${encodeURIComponent(reason)}`,{method:'POST'});toast('Знание отклонено');await loadKnowledge()}catch(e){toast(e.message)}});
    }
  }catch(e){$('#kbStatus').textContent=`Не удалось загрузить базу знаний: ${e.message}`}
}
$('#kbUploadForm').onsubmit=async e=>{e.preventDefault();const file=$('#kbFile').files[0];if(!file)return;const fd=new FormData();fd.append('file',file);try{const r=await api('/api/knowledge/upload',{method:'POST',body:fd});toast(`Документ принят. Задание #${r.job_id}`);e.target.reset();await loadKnowledge()}catch(x){toast(x.message)}};
$('#kbProcess').onclick=async()=>{try{const r=await api('/api/knowledge/process',{method:'POST'});toast(`Обработка запущена. Задание #${r.job_id}`);await loadKnowledge()}catch(e){toast(e.message)}};

async function boot(){try{me=await api('/api/me');$('#login').classList.add('hidden');$('#app').classList.remove('hidden');$('#userName').textContent=me.display_name;$('#userRole').textContent=me.role==='admin'?'Администратор':'Сотрудник';$('#avatar').textContent=(me.display_name[0]||'A').toUpperCase();if(me.role==='admin')$('#kbAdmin').classList.remove('hidden');await loadProjects();if(me.role==='admin'){$('.sidebar').insertAdjacentHTML('beforeend','<button class="nav" id="adminNav">⚙ <span>Сотрудники</span></button>');$('#adminNav').onclick=()=>show('admin')}}catch{$('#login').classList.remove('hidden');$('#app').classList.add('hidden')}}
$('#loginForm').onsubmit=async e=>{e.preventDefault();const f=new FormData(e.target);try{await api('/api/auth/login',{method:'POST',body:JSON.stringify(Object.fromEntries(f))});$('#loginError').textContent='';await boot()}catch(x){$('#loginError').textContent=x.message}};
$('#logout').onclick=async()=>{await api('/api/auth/logout',{method:'POST'});location.reload()};
document.querySelectorAll('.nav[data-view]').forEach(b=>b.onclick=async()=>{show(b.dataset.view);if(b.dataset.view==='projects')await loadProjects();if(b.dataset.view==='personal')await loadPersonal();if(b.dataset.view==='knowledge')await loadKnowledge()});
$('#newProject').onclick=$('#newProjectTop').onclick=openModal;$('#closeModal').onclick=()=>$('#modal').classList.add('hidden');$('#modal').onclick=e=>{if(e.target.id==='modal')$('#modal').classList.add('hidden')};
$('#projectForm').onsubmit=async e=>{e.preventDefault();const f=new FormData(e.target);try{const p=await api('/api/projects',{method:'POST',body:JSON.stringify(Object.fromEntries(f))});$('#modal').classList.add('hidden');e.target.reset();await loadProjects();await openProject(p.id);toast('Проект создан')}catch(x){toast(x.message)}};
$('#backProjects').onclick=()=>{show('projects');loadProjects()};
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>setProjectTab(b.dataset.tab));
$('#projectChatForm').onsubmit=e=>{e.preventDefault();send(e.target,`/api/projects/${activeProject}/chat/messages`,'#projectMessages',async()=>{const d=await api(`/api/projects/${activeProject}/chat`);renderMessages('#projectMessages',d.messages)})};
$('#personalChatForm').onsubmit=e=>{e.preventDefault();send(e.target,`/api/chats/${personalChatId}/messages`,'#personalMessages',loadPersonal)};
$('#fileInput').onchange=async e=>{const file=e.target.files[0];if(!file)return;const fd=new FormData();fd.append('file',file);try{await api(`/api/projects/${activeProject}/files`,{method:'POST',body:fd});const d=await api(`/api/projects/${activeProject}`);renderFiles(d.files);toast('Файл загружен')}catch(x){toast(x.message)}e.target.value=''};
$('#addMemberForm').onsubmit=async e=>{e.preventDefault();const username=new FormData(e.target).get('username');try{await api(`/api/projects/${activeProject}/members`,{method:'POST',body:JSON.stringify({username})});const d=await api(`/api/projects/${activeProject}`);renderMembers(d.members,d.project.owner_id);e.target.reset();$('#memberMessage').textContent='Сотрудник добавлен в проект.'}catch(x){$('#memberMessage').textContent=x.message}};
$('#createUserForm').onsubmit=async e=>{e.preventDefault();try{const r=await api('/api/users',{method:'POST',body:JSON.stringify(Object.fromEntries(new FormData(e.target)))});e.target.reset();$('#adminMessage').textContent=`Аккаунт ${r.username} создан.`}catch(x){$('#adminMessage').textContent=x.message}};
$('#devTeamRefresh').onclick=()=>loadDevTeamStatus(activeProject);
boot();
