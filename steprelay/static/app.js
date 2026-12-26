'use strict'
const $ = id => document.getElementById(id)
const esc = value => String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;')
  .replaceAll('"','&quot;').replaceAll("'",'&#39;')
const pretty = obj => JSON.stringify(obj, null, 2)
const time = value => new Date(value * 1000).toLocaleTimeString('zh-CN', { hour12:false })
const status = {succeeded:'已完成', waiting:'待审批', rejected:'已拒绝', cancelled:'已取消', blocked:'等待依赖',
  failed:'执行失败', running:'执行中', ready:'已就绪', retry:'等待重试', compensated:'已补偿', preview:'计划预览'}
const reasons = {deadline:'超过流程时限', budget_exhausted:'执行预算耗尽', transient_error:'临时故障',
  approval_rejected:'复核员拒绝', tool_revision_mismatch:'工具版本已变化', tool_rejected:'工具拒绝执行',
  tool_error:'工具执行异常', lease_expired:'租约过期', output_too_large:'输出超限', invalid_output:'输出格式错误'}
const titles = {'run.submitted':'提交运行','run.succeeded':'流程完成','run.failed':'流程失败',
  'run.cancelled':'取消流程','run.waiting':'等待人工决策','run.running':'恢复调度','node.ready':'节点就绪',
  'node.claimed':'领取任务','node.succeeded':'执行成功','node.cancelled':'停止任务','node.failed':'执行失败',
  'node.retry':'安排重试','approval.requested':'申请审批','approval.approve':'复核通过',
  'approval.reject':'复核拒绝','outbox.published':'工单已写入','outbox.revoked':'补偿撤销'}
const pill = state => `<span class="pill ${state}">${status[state]}</span>`
let token, session, catalog, selectedRun, current, selectedNode, replay, history = [], effects = []
let busy = false, epoch = 0, listVersion, submissionKey, startKey

async function request(path, data, key) {
  const headers = token ? {Authorization:'Bearer ' + token} : {}
  if (data) headers['Content-Type'] = 'application/json'
  if (key) headers['Idempotency-Key'] = key
  const res = await fetch('/api/' + path, {method:data ? 'POST':'GET', headers, body:data ? JSON.stringify(data) : undefined})
  const body = await res.json()
  if (!res.ok) throw Error(body.error || '操作失败')
  return body
}
function feedback(message = '') {
  $('banner').textContent = message
  $('banner').hidden = !message
}
const tool = name => catalog.tools.find(item => item.name === name)
const currentView = () => replay || current
const canEdit = () => catalog.actor.role === 'operator'
const showInfo = node => {
  if (!node.publish) return ''
  if (node.decision) return node.decision === 'approve' ? ' · 已批准' : ' · 已拒绝'
  return node.status === 'waiting' ? ' · 待复核' : ' · 受控写入'
}

function edges() {
  const graph = $('graph')
  const svg = $('edges')
  if (!svg) return
  const box = graph.getBoundingClientRect()
  const mobile = matchMedia('(max-width:690px)').matches
  const cards = Object.fromEntries([...graph.querySelectorAll('[data-node]')].map(el => [el.dataset.node,el]))
  const paths = []
  svg.setAttribute('width',box.width)
  svg.setAttribute('height',box.height)
  for (const target of currentView().nodes) {
    const to = cards[target.id].getBoundingClientRect()
    for (const from of target.needs || []) {
      const rect = cards[from].getBoundingClientRect()
      let x,y,a,b,route
      if (mobile) {
        x = rect.left + rect.width/2 - box.left
        y = rect.bottom - box.top
        a = to.left + to.width/2 - box.left
        b = to.top - box.top
        const h = (y+b)/2
        route = b-y > 70 ? `M${x},${y} V${y+8} H7 V${b-9} H${a} V${b}` : `M${x},${y} C${x},${h} ${a},${h} ${a},${b}`
      } else {
        x = rect.right - box.left
        y = rect.top + rect.height/2 - box.top
        a = to.left - box.left
        b = to.top + to.height/2 - box.top
        const mid = (x+a)/2
        route = `M${x},${y} C${mid},${y} ${mid},${b} ${a},${b}`
      }
      const stroke = cards[from].classList.contains('succeeded') ? '#76bca9' : '#a5adc2'
      paths.push(`<path d="${route}" fill="none" stroke="${stroke}" stroke-width="1.6"/><circle cx="${a}" cy="${b}" r="2.6" fill="${stroke}"/>`)
    }
  }
  svg.innerHTML = paths.join('')
}

function diagram(run) {
  const groups = [], levels = new Map()
  for (const n of run.nodes) {
    const level = Math.max(-1,...(n.needs || []).map(id=>levels.get(id)))+1
    levels.set(n.id,level)
    if (!groups[level]) groups[level] = []
    groups[level].push(n)
  }
  $('graph').innerHTML = '<svg id="edges" aria-hidden="true"></svg>' + groups.map(items =>
    '<div class="layer">'+items.map(n=>`
    <button data-node="${n.id}" class="node ${n.status} ${n.id===selectedNode?'selected':''}" aria-pressed="${n.id===selectedNode}">
      <strong class="truncate">${esc(tool(n.tool)?.title || n.tool)}</strong>
      <span class="mini"><i></i>${status[n.status]}<span class="grow"></span><code class="truncate">${n.id}</code></span>
    </button>`).join('')+'</div>').join('')
  requestAnimationFrame(edges)
}

function detail(run) {
  const item = run.nodes.find(node=>node.id===selectedNode) || run.nodes[0]
  $('node-name').textContent = item.id + ' · ' + item.tool + showInfo(item)
  const inputs = (item.needs || []).map(id=>run.nodes.find(n=>n.id===id))
  const args = {...item.args}
  const block = (title,value) => `<p class="muted">${title}</p><pre>${esc(pretty(value))}</pre>`
  $('details').innerHTML = `
    <div class="row"><strong>${esc(tool(item.tool)?.title || item.tool)}</strong>${pill(item.status)}
      <span class="grow"></span><span class="muted">尝试 ${item.attempt || 0} / ${item.attempts || 1}</span></div>
    <p class="muted">前置节点　${(item.needs || []).join('、') || '无'}　·　工具版本 v${item.revision || 1}</p>
    ${item.error ? `<p role="alert">${esc(reasons[item.error]||item.error)}</p>` : ''}
    ${item.reviewer ? `<p class="muted">复核员　${esc(item.reviewer)}</p>` : ''}
    ${item.output ? block('执行结果',item.output) : ''}
    ${Object.keys(args).length ? block('工具参数',args) : ''}
    ${inputs.length ? block('前置输出',Object.fromEntries(inputs.map(n=>[n.id,n.output || null]))) : ''}
    ${item.fingerprint ? block('审批指纹',item.fingerprint) : ''}`
}

function actionBar(run) {
  const waiting = run.nodes.find(node=>node.status==='waiting')
  let title, description, buttons = '', tone=run.status
  if (replay) {
    title = `正在回放第 ${run.seq} 个事件`
    description = '当前为历史快照。回放只读取日志，工具不会再次执行。'
    buttons = '<button data-action="live">返回实时</button>'
  } else if (!run.id) {
    title = '先运行一条示例流程'
    description = '两项检查并行执行，超时节点自动重试。复核通过后，工单将写入本机发件箱。'
    if (canEdit()) buttons = '<button data-action="start" class="primary">运行示例</button>'
  } else if (waiting) {
    const data = run.nodes.find(n=>n.id===waiting.needs[0])?.output
    tone = 'waiting'
    title = '等待复核 · ' + waiting.id + '　' + (waiting.args.queue || '')
    description = (data?.title || '') +' '+ (data?.description || '')+ ' 指纹 ' + waiting.fingerprint.slice(0,12)
    buttons = '<button data-action="inspect">核对输入</button>'
    if (catalog.actor.role==='reviewer' && catalog.actor.name!==run.creator) {
      buttons += '<button class="danger" data-action="reject">拒绝</button><button class="primary" data-action="approve">批准并继续</button>'
    } else if (session.demo) buttons += '<button class="primary" data-action="switch">切换至复核员</button>'
  } else if (run.status==='succeeded') {
    title = effects.length ? '工单已写入本地发件箱' : '全部节点已完成'
    description = effects.length ? '交付记录 ' + effects.map(e=>e.body.delivery_id || e.node).join('、') : '选择节点查看运行结果。'
    if (effects.length) buttons = '<button data-action="inspect">查看工单</button>'
  } else if (run.status==='running') {
    title = '正在执行'
    description = '可选择节点检查输入与结果。审批或失败时，当前视图会自动更新。'
  } else {
    const last = history.at(-1)?.details.reason
    title = run.status==='failed' ? '流程未完成' : '本次运行已取消'
    description = (reasons[last] || '') + (effects.length ? ' · 已按提交顺序逆向撤销 '+effects.length+' 条工单。' : ' · 没有生效的工单。')
    if (effects.length) buttons = '<button data-action="inspect">查看补偿记录</button>'
  }
  if (run.id && !replay && session.demo && !canEdit() && !waiting) buttons += '<button data-action="switch">切换至操作员</button>'
  $('actions').innerHTML = `<div class="actions ${tone}"><div class="copy"><strong>${esc(title)}</strong><p>${esc(description)}</p></div>${buttons}</div>`
}

function render() {
  const run = currentView()
  if (!run) return
  const done = run.nodes.filter(n=>n.status==='succeeded').length
  const previous = run.nodes.find(n=>n.id===selectedNode)
  if (!previous) selectedNode = (run.nodes.find(n=>n.status==='waiting') || run.nodes[0]).id
  const canCancel = run.creator===catalog.actor.name && canEdit() && ['running','waiting'].includes(run.status) && !replay
  $('summary').innerHTML = `<div class="row"><h1>${esc(run.name)}</h1>${pill(run.status)}<span class="grow"></span>
    ${canCancel ? '<button data-action="cancel" class="danger">取消运行</button>' : ''}
    ${canEdit() && run.id && !replay ? '<button data-action="copy">复制为新计划</button>' : ''}</div>
    <div class="meta"><span>${run.id ? '运行 <code>'+run.id.slice(0,12)+'</code>' : '事件响应模板'}</span>
      <span>完成 <b>${done} / ${run.nodes.length}</b> 节点</span><span>剩余预算 <b>${run.remaining ?? run.budget} / ${run.budget}</b> 次</span>
      <span>${run.id ? '发起人 <b>'+esc(run.creator)+'</b>　到期 '+time(run.deadline) : '时限 '+ run.timeout/60 +' 分钟'}</span></div>`
  diagram(run)
  detail(run)
  actionBar(run)
  $('live').hidden = !replay
  $('total').textContent = history.length ? history.length+' 条 · 点击回放' : ''
  $('history').innerHTML = [...history].reverse().map(e=>`
    <button class="event ${e.seq===replay?.seq?'selected':''}" data-at="${e.seq}">
      <code>#${e.seq}</code>${esc(titles[e.kind]||e.kind)}<span class="truncate">${esc(e.node||'')}</span>
      <span class="grow"></span><span class="truncate">${esc(e.actor)}</span><code>${time(e.at)}</code></button>`).join('') ||
    '<p class="empty">运行后将在这里显示领取任务、故障重试、审批和交付事件。点击任一事件可查看当时的流程状态。</p>'
}

function sidebar(items) {
  const version = [selectedRun,...items.map(r=>r.id+r.seq)].join(',')
  if (listVersion===version) return
  listVersion = version
  $('count').textContent = items.length
  $('runs').innerHTML = items.map(r=>`<button class="run ${selectedRun===r.id?'active':''}" data-run="${r.id}">
      <strong class="truncate">${esc(r.name)}</strong><small class="${r.status}"><i></i>${status[r.status]}<span class="grow"></span>${time(r.created)}</small>
    </button>`).join('') || '<p class="muted">暂无运行记录</p>'
  $('run-select').innerHTML = items.map(r=>`<option value="${r.id}">${status[r.status]} · ${esc(r.name)}</option>`).join('') ||
    '<option>暂无运行记录</option>'
  if (selectedRun) $('run-select').value=selectedRun
}

async function sync(force=false) {
  if (!catalog || (!force && (busy || replay || document.hidden))) return
  const gen=++epoch
  busy=true
  try {
    const items=await request('runs')
    if (gen!==epoch) return
    if (!selectedRun && items.length) selectedRun=items[0].id
    sidebar(items)
    $('connection').textContent = session.demo ? '本机演示' : '已连接'
    if (!selectedRun) {
      if (!current || force) {
        const plan=catalog.plans[0]
        current={...plan,status:'preview',nodes:plan.nodes.map(n=>({...n,status:'blocked'}))}
        render()
      }
      return
    }
    if (!force && current?.id===selectedRun && history.length===current.seq && items.find(r=>r.id===selectedRun)?.seq===current.seq) return
    const same = current?.id===selectedRun
    const [run,events,outbox] = await Promise.all(['','/events?after='+(same ? current.seq : 0),'/outbox'].map(path=>request('runs/'+selectedRun+path)))
    if (gen!==epoch) return
    if (!same) selectedNode=null
    const waiting = run.nodes.find(n=>n.status==='waiting')
    if (waiting && !current?.nodes.some(n=>n.id===waiting.id && n.status==='waiting')) selectedNode=waiting.id
    let nextEvents = (same ? history : []).concat(events).filter(e=>e.seq<=run.seq)
    if (nextEvents.length!==run.seq) nextEvents=(await request('runs/'+selectedRun+'/events')).slice(0,run.seq)
    // A worker can commit between requests. Align delivery state with this snapshot.
    let nextEffects=outbox
    if (run.nodes.filter(n=>n.publish && n.output).length !== outbox.length ||
        outbox.some(e=>e.state==='active' && run.nodes.find(n=>n.id===e.node)?.status==='compensated')) {
      nextEffects=await request('runs/'+selectedRun+'/outbox')
    }
    if (gen!==epoch) return
    current=run
    history=nextEvents
    effects=nextEffects.filter(e=>e.published_seq<=run.seq)
    render()
  } catch(error) {
    if (gen===epoch) {
      $('connection').textContent='连接中断'
      feedback(error.message)
    }
  } finally {
    if (gen===epoch) busy=false
  }
}
async function signIn(value) {
  token=value
  const next=await request('catalog')
  if (catalog && next.actor.tenant!==catalog.actor.tenant) location.reload()
  catalog=next
  $('workspace').textContent = session.demo ? catalog.actor.tenant : catalog.actor.tenant+' / '+catalog.actor.name
  $('role').hidden=!session.demo
  $('role').value=catalog.actor.role
  $('logout').hidden=session.demo
  $('new').disabled=!canEdit()
  $('catalog').innerHTML=catalog.tools.map(t=>`<p><strong>${esc(t.name)} · ${esc(t.title)}</strong>
    ${t.publish?'（需要审批）':''}　上游 ${esc(t.consumes?.join('、') || (t.consumes ? '无':'任意'))}<br>
    ${Object.entries(t.fields).map(([name,field])=>esc(name)+' · '+field.type+' ≤ '+field.max).join('，')}</p>`).join('')
  replay=null
  await sync(true)
}
function selectRun(id) {
  selectedRun=id
  replay=null
  feedback()
  return sync(true)
}
function openEditor(mode) {
  const readOnly=mode==='view'
  const plan = current && {name:current.name, timeout:current.timeout, budget:current.budget,
    nodes:current.nodes.map(({id,tool,needs,args,attempts})=>({id,tool,needs,args,attempts}))}
  const choices=[...catalog.plans,plan]
  $('template').innerHTML=choices.map((p,i)=>`<option value="${i}">${esc(i===2?'当前流程':p.name)}</option>`).join('')
  $('template').parentElement.hidden=readOnly
  $('template').value=mode==='new'?'0':'2'
  $('template').onchange=()=>{
    const chosen=choices[$('template').value]
    $('json').value=pretty(chosen)
    const source=chosen.nodes.find(n=>n.tool==='incident')
    $('parameters').hidden=readOnly || !source
    if (source) for (const field of ['title','minutes','affected']) $('param-'+field).value=source.args[field]
    submissionKey=crypto.randomUUID()
  }
  $('template').onchange()
  $('json').readOnly=readOnly
  $('editor-title').textContent=readOnly?'查看计划':'新建工作流'
  $('problem').textContent=''
  $('submit').parentElement.hidden=readOnly
  $('editor').showModal()
}

async function click(event) {
  const button=event.target.closest('button')
  if (!button || !catalog) return
  const {action,run,node,at}=button.dataset
  feedback()
  if (button.hasAttribute('data-close')) return $('editor').close()
  if (button.id==='logout') return location.reload()
  if (button.id==='new') return openEditor('new')
  if (button.id==='source') return openEditor('view')
  if (button.id==='refresh' || button.id==='live' || action==='live') return selectRun(selectedRun)
  if (run) return selectRun(run)
  if (node || action==='inspect') {
    selectedNode=node || (current.nodes.find(n=>n.status==='waiting') || current.nodes.find(n=>n.publish))?.id
    const view = currentView()
    diagram(view)
    detail(view)
    $('details').scrollTop=0
    if (action==='inspect') $('details').scrollIntoView({block:'nearest'})
    else document.querySelector('[data-node="'+node+'"]')?.focus({preventScroll:true})
    return
  }
  if (at) {
    const gen=++epoch
    busy=false
    const view = await request('runs/'+selectedRun+'/replay?at='+at)
    if (gen!==epoch) return
    replay=view
    selectedNode=history.find(e=>e.seq===Number(at))?.node || selectedNode
    render()
    return
  }
  if (!action) return
  if (action==='copy') return openEditor('copy')
  if (action==='switch') return signIn(session.sessions[canEdit()?'reviewer':'operator'])
  const gate=current.nodes.find(n=>n.status==='waiting')
  button.disabled=true
  try {
    if (action==='start') {
      startKey ||= crypto.randomUUID()
      const created=await request('runs',catalog.plans[0],startKey)
      startKey=null
      return selectRun(created.id)
    }
    if (action==='cancel' && confirm('确认取消流程并撤销本次运行已写入的工单？')) {
      await request('runs/'+current.id+'/cancel',{})
    }
    if (action==='approve'||action==='reject') {
      await request('runs/'+current.id+'/review',{node:gate.id,fingerprint:gate.fingerprint,decision:action})
    }
    await sync(true)
  } finally {button.disabled=false}
}

$('create').onsubmit=async event=>{
  event.preventDefault()
  $('submit').disabled=true
  try {
    const plan=JSON.parse($('json').value)
    const created=await request('runs',plan,submissionKey)
    $('editor').close()
    await selectRun(created.id)
  } catch(error) {$('problem').textContent=error.message}
  finally {$('submit').disabled=false}
}
$('parameters').oninput=()=>{
  const plan=JSON.parse($('json').value)
  const source=plan.nodes.find(n=>n.tool==='incident')
  source.args.title=$('param-title').value
  source.args.minutes=Number($('param-minutes').value)
  source.args.affected=Number($('param-affected').value)
  if (source.args.title) plan.name=source.args.title + ($('template').value==='1'?' · 补偿演练':' · 事件分级')
  $('json').value=pretty(plan)
  submissionKey=crypto.randomUUID()
}
$('json').oninput=()=>{
  // Raw edits may replace the graph entirely. Do not overwrite them with template fields.
  $('parameters').hidden=true
  submissionKey=crypto.randomUUID()
}
$('role').onchange=event=>signIn(session.sessions[event.target.value]).catch(error=>feedback(error.message))
$('run-select').onchange=event=>selectRun(event.target.value)
$('signin').onsubmit=async event=>{
  event.preventDefault()
  try {
    await signIn($('token').value)
    $('token').value=''
    $('login').close()
  } catch(error) {$('login-error').textContent=error.message}
}
$('login').oncancel=event=>event.preventDefault()
document.addEventListener('click',event=>click(event).catch(error=>feedback(error.message)))
new ResizeObserver(edges).observe($('graph'))
async function bootstrap() {
  session=await request('session')
  if (session.demo) await signIn(session.sessions.operator)
  else $('login').showModal()
  setInterval(()=>sync(),1000)
}
bootstrap().catch(error=>feedback(error.message))
