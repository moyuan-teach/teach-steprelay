// Optional browser smoke test: NODE_PATH can point at an existing Playwright installation.
import {createRequire} from 'node:module'
import {spawn} from 'node:child_process'
import {mkdtemp, rm} from 'node:fs/promises'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {once} from 'node:events'
import assert from 'node:assert/strict'
const {chromium}=createRequire(import.meta.url)('playwright')
const root=await mkdtemp(join(tmpdir(),'steprelay-browser-'))
const server=spawn('python3',['-B','-m','steprelay','serve','--port','0','--db',join(root,'ui.db')],
                   {stdio:['ignore','pipe','inherit']})
let browser
try {
  const [data]=await Promise.race([once(server.stdout,'data'),once(server,'exit').then(()=>{throw Error('服务启动失败')})])
  const address=data.toString().match(/http:\/\/127\.0\.0\.1:\d+\//)[0]
  browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE_PATH||undefined})
  const page=await browser.newPage({viewport:{width:1440,height:900}})
  page.setDefaultTimeout(8000)
  const errors=[]
  page.on('pageerror',err=>errors.push(err.message))
  const screenshot=async name=>{if(process.env.CA_PREVIEW)await page.screenshot({path:join(process.env.CA_PREVIEW,'steprelay-'+name+'.png')})}
  const button=name=>page.getByRole('button',{name,exact:true})
  await page.goto(address)
  assert.match(await page.title(), /^StepRelay /)
  await button('运行示例').click()
  await button('切换至复核员').waitFor()
  assert.equal(await page.locator('.node').count(),6)
  await screenshot('approval')
  await button('切换至复核员').click()
  await button('批准并继续').click()
  await button('查看工单').waitFor()
  await button('查看工单').click()
  assert.match(await page.locator('#details').innerText(),/delivery_id/)
  await page.locator('[data-at="1"]').click()
  await page.getByText('正在回放第 1 个事件').waitFor()
  assert.equal(await page.locator('.node.succeeded').count(),0)
  await page.locator('#live').click()
  await button('切换至操作员').click()
  await page.locator('#new').click()
  await page.locator('#template').selectOption('1')
  await page.locator('#param-title').fill('控制台工单试跑')
  await page.locator('#param-affected').fill('980')
  await page.locator('#submit').click()
  await page.getByRole('heading',{name:'控制台工单试跑 · 补偿演练'}).waitFor()
  await button('切换至复核员').click()
  await button('批准并继续').click()
  await button('查看补偿记录').waitFor()
  await screenshot('rollback')
  for (const width of [390,320]) {
    await page.setViewportSize({width,height:844})
    await page.evaluate(()=>window.scrollTo(0,0))
    await page.waitForTimeout(100)
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width)
    await screenshot('mobile-'+width)
  }
  await page.reload()
  await button('查看补偿记录').waitFor()
  assert.deepEqual(errors,[])
  console.log('OK: approval, local delivery, replay, compensation, restart view, narrow screens')
} finally {
  await browser?.close()
  if (server.exitCode===null) {
    const exit=once(server,'exit')
    server.kill()
    await exit
  }
  await rm(root,{recursive:true,force:true})
}
