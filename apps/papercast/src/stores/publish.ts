/**
 * 作品库直投：**一件作品 → 一个渠道 → 一次人工确认**。
 *
 * 为什么单独一个 store：这条路径不经过流水线闸门（那条路只有运行正停在 publish 阶段的
 * `waiting` 时才能用，见 components/viewers/PublishViewer.vue）。规则集中写在这里：
 *
 * 1. 真投递前必须过 `ui.askConfirm()` —— 默认动作排第一、按钮是动词、说清账号与不可逆；
 * 2. 「仅存草稿」走后端 `confirmed=false`：只落 export/，一个发布接口都不调；
 * 3. 四种结果（发出了 / 投不了 / 失败了 / 存了草稿）都有回执（气泡 + 面板内回执卡），
 *    不许「点了没反应」；
 * 4. 文案一律用后端拣好的那一份：**前端不挑变体**（渠道 → 变体的规则只存在于后端一处），
 *    界面只允许改标题/正文/标签，改完由后端重新过平台规则。
 */

import { defineStore } from 'pinia'
import { api } from '../api'
import { useRunsStore } from './runs'
import { useUiStore } from './ui'
import type { RunDraft, RunDrafts, RunImages, RunPublishResult, RunVariantItem } from '../types'

/** 一个渠道上界面改过的字段；只送非空项，后端没收到就用自己的那份 */
export interface DraftEdit {
  title?: string
  content?: string
  tags?: string
}

/** 渠道别名：作品库传过来的可能是作品归属平台（xhs），草稿里的 id 也是规范 id，两边都要认 */
function sameChannel(a: string, b: string): boolean {
  const norm = (x: string) => {
    const k = (x ?? '').trim().toLowerCase()
    if (k === 'xiaohongshu' || k === 'redbook') return 'xhs'
    if (k === 'bili') return 'bilibili'
    if (k === 'twitter' || k === 'x-com' || k === 'en') return 'x'
    return k
  }
  return norm(a) === norm(b)
}

/**
 * 选出当前该看的那份草稿。**纯函数**：Pinia options store 的 getter 之间互相 `this.draft`
 * 拿不到类型（本仓库其它 store 也没有先例），所以跨 getter 的复用都走这个函数。
 */
function pickDraft(data: RunDrafts | null, channelId: string): RunDraft | null {
  if (!data || !data.channels.length) return null
  return data.channels.find((c) => sameChannel(c.channelId, channelId)) ?? data.channels[0]
}

/** 界面上的文案：改过就用改过的，没改过用后端拣好的那一份 */
function textOf(state: { data: RunDrafts | null; channelId: string; edits: Record<string, DraftEdit> }) {
  const d = pickDraft(state.data, state.channelId)
  const edit = (d && state.edits[d.channelId]) || {}
  return {
    title: edit.title ?? d?.title ?? '',
    content: edit.content ?? d?.body ?? '',
    tags: (edit.tags ?? (d?.tags ?? []).join(' ')).trim(),
  }
}

export const usePublishStore = defineStore('publish', {
  state: () => ({
    /** 面板是否打开 */
    open: false,
    runId: '',
    runTitle: '',
    /** 当前选中的渠道（原始写法，可能是 'xhs'） */
    channelId: '',
    data: null as RunDrafts | null,
    loading: false,
    error: '',
    /** '' | 'draft' | 'publish' | 'video' | 'schedule' —— 正在做什么，用来禁按钮 */
    busy: '' as '' | 'draft' | 'publish' | 'video' | 'schedule',
    /** 投递是从头等到尾的一次请求（渠道那边在开浏览器、填稿、逐张传图），这里如实数秒给人看 */
    elapsed: 0,
    _since: 0,
    _tick: undefined as number | undefined,
    /** 最近一次调用的回执（真投递、落草稿都记） */
    result: null as RunPublishResult | null,
    /** 草稿数据是什么时候、为哪条运行读的 —— 用来做 60 秒内的复用，见 load() */
    loadedAt: 0,
    _loadedFor: '',
    /** 界面改过的文案，按渠道存：切来切去不会把编辑丢掉 */
    edits: {} as Record<string, DraftEdit>,
    /** 可增删的配图（运行级：一套图各渠道共用），读 /api/runs/:id/images */
    images: null as RunImages | null,
    /** 配图是否在存（禁按钮用） */
    imagesSaving: false,
    /** 存图出错时的原话 */
    imagesError: '',
    /** 这条运行写过的**全部**文案变体（同平台多份也列；只读，切一版只是把文案填进表单） */
    variants: null as RunVariantItem[] | null,
    /** 当前表单里的文案是从哪一版变体带过来的（'' = 后端默认那一份） */
    variantPicked: '',
  }),

  getters: {
    /** 当前渠道的草稿 */
    draft(state): RunDraft | null {
      return pickDraft(state.data, state.channelId)
    },
    /** 当前渠道界面上的文案（改过就用改过的） */
    text(state) {
      return textOf(state)
    },
    /** 这个渠道现在真的能投吗（后端判的 ready + suitable，前端不自己下结论） */
    canPublish(state): boolean {
      const d = pickDraft(state.data, state.channelId)
      return Boolean(d && d.hasDraft && d.suitable && d.ready)
    },
    /** 投不了的说明：优先说后端的原话 */
    blockedReason(state): string {
      const d = pickDraft(state.data, state.channelId)
      if (!d) return ''
      if (!d.hasDraft) return d.reason || '这个渠道拿不到可投的文案'
      if (!d.suitable) return d.reason
      if (!d.ready) return d.reason || d.detail || '渠道还没就绪'
      return ''
    },
    /** 这条运行是不是已经投过一遍了（后端从成片回执里查出来的） */
    previous(state) {
      return state.data?.previous ?? null
    },
  },

  actions: {
    /** 打开面板：带上这条运行与想投的渠道（渠道来自作品库那一件作品的平台） */
    async openFor(runId: string, runTitle: string, channelId = '') {
      this.open = true
      this.runId = runId
      this.runTitle = runTitle
      this.channelId = channelId
      this.result = null
      this.error = ''
      if (this._loadedFor !== runId) {
        this.data = null   // 换了一条运行才清掉旧的
        this.variants = null
        this.variantPicked = ''
      }
      this.images = null
      await Promise.all([this.load(), this.loadImages(), this.loadVariants()])
    },

    close() {
      this.open = false
      this.busy = ''
      this.result = null
      this.error = ''
      // 数据留着（60 秒内复用，见 load()）：重开面板不用再等一次探测；
      // 过期或想看最新时点面板里的「重新检查」
    },

    /** 读逐渠道草稿（真产物 + 真登录态）。读不到就说读不到，不编。
     *
     * 读一次要真去问渠道能不能收（渠道那边冷启动要新起一个浏览器，几件事撞一起还会排队），
     * 所以同一条运行 60 秒内**复用上次结果**：关掉面板再点一次不该再等一遍；要看最新的点「重新检查」。 */
    async load(force = false) {
      if (!this.runId) return
      if (!force && this.data && this._loadedFor === this.runId && Date.now() - this.loadedAt < 60_000) return
      this.loading = true
      this.error = ''
      try {
        const data = await api.listRunDrafts(this.runId)
        // 选中的渠道后端不认识（例如作品库传了 'xiaohongshu' 而规范 id 是 'xhs'）→ 落到真实的那一个
        const picked = pickDraft(data, this.channelId)
        this.channelId = picked?.channelId ?? ''
        this.data = data
        this._loadedFor = this.runId
        this.loadedAt = Date.now()
      } catch (e) {
        this.error = (e as Error).message
        this.data = null
      } finally {
        this.loading = false
      }
    },

    select(channelId: string) {
      this.channelId = channelId
      this.result = null
    },

    /** 读这条运行的全部文案变体（只读、不探测渠道，很快；失败就静默留空） */
    async loadVariants() {
      const runId = this.runId
      if (!runId) return
      try {
        const res = await api.listRunVariants(runId)
        if (this.runId !== runId) return          // 切了 run：旧响应不许覆盖新的
        this.variants = res.variants
      } catch {
        if (this.runId === runId) this.variants = null
      }
    },

    /**
     * 换一版文案：把那一版的标题/正文/标签填进表单（走 edits，不覆盖后端拣的那份）。
     *
     * 为什么要这个：投递口径「一个渠道一份」，同平台的 xhs-hook / xhs-peer / xhs-reviewer
     * 在界面里根本看不到（2026-10-29 用户要四版都看才发现）。切一版 = 换表单，发出去的
     * 仍是同一件作品、同一套图，只是文案换成选中的那一版。
     */
    pickVariant(variant: string) {
      const d = pickDraft(this.data, this.channelId)
      const v = (this.variants ?? []).find((x) => x.variant === variant)
      if (!d || !v) return
      this.variantPicked = variant
      this.edits[d.channelId] = { ...(this.edits[d.channelId] ?? {}),
        title: v.title, content: v.body, tags: v.tags.join(' ') }
    },

    /** 改文案：只存起来，发出时一起带上（改动是否合规由后端再判一次） */
    edit(field: 'title' | 'content' | 'tags', value: string) {
      const d = pickDraft(this.data, this.channelId)
      if (!d) return
      const cur = this.edits[d.channelId] ?? {}
      this.edits[d.channelId] = { ...cur, [field]: value }
    },

    resetEdit() {
      const d = pickDraft(this.data, this.channelId)
      if (d) delete this.edits[d.channelId]
      this.variantPicked = ''
    },

    /** 读可选配图与当前选择。与草稿分开读（这个不探测渠道，很快）。 */
    async loadImages() {
      if (!this.runId) return
      this.imagesError = ''
      try {
        this.images = await api.listRunImages(this.runId)
      } catch (e) {
        this.images = null
        this.imagesError = (e as Error).message
      }
    },

    /** 勾 / 去一张配图：写后端 poster/selected.json，并把草稿里的张数就地更新 */
    async toggleImage(path: string) {
      const imgs = this.images
      if (!imgs || this.imagesSaving) return
      const next = imgs.selected.includes(path)
        ? imgs.selected.filter((p) => p !== path)
        : [...imgs.selected, path]
      await this.saveImages(next)
    },

    /** 恢复自动选图顺序（后端删掉 selected.json） */
    async resetImages() {
      if (!this.images || this.imagesSaving) return
      await this.saveImages([])
    },

    /** 存一套选图；`paths` 为空 = 恢复自动顺序。 */
    async saveImages(paths: string[]) {
      if (this.imagesSaving) return
      const ui = useUiStore()
      this.imagesSaving = true
      this.imagesError = ''
      try {
        this.images = await api.saveRunImages(this.runId, paths)
        this.applyImagesToDrafts()
        ui.toast(
          paths.length ? `配图已更新：这次投 ${paths.length} 张` : '已恢复自动选图',
          'info',
        )
      } catch (e) {
        this.imagesError = (e as Error).message
        ui.toast(`配图没改成：${this.imagesError}`, 'err')
      } finally {
        this.imagesSaving = false
      }
    },

    /**
     * 把新的选图就地写进草稿里的 images/cover，不重新探测渠道。
     * 选图是运行级的（各渠道共用同一套图），所以每个渠道都换成这一套。
     */
    applyImagesToDrafts() {
      const imgs = this.images
      if (!imgs || !this.data) return
      const byPath = new Map(imgs.candidates.map((c) => [c.path, c]))
      const media = imgs.selected.map((path) => {
        const c = byPath.get(path)
        return { path, name: c?.name || path.split('/').pop() || path, url: c?.url || '' }
      })
      for (const ch of this.data.channels) {
        if (!ch.hasDraft) continue
        ch.images = media
        if (media.length) ch.cover = media[0]
        else if (ch.cover) ch.cover = null
      }
    },

    /** 有改动才带 overrides；标签用空格/逗号分隔，去掉前导 # */
    overrides(): { title?: string; content?: string; tags?: string[] } {
      const d = pickDraft(this.data, this.channelId)
      if (!d) return {}
      const t = textOf(this)
      const out: { title?: string; content?: string; tags?: string[] } = {}
      if (t.title.trim() && t.title.trim() !== (d.title ?? '').trim()) out.title = t.title.trim()
      if (t.content.trim() && t.content.trim() !== (d.body ?? '').trim()) out.content = t.content.trim()
      const tags = t.tags.split(/[\s,，]+/).map((x: string) => x.replace(/^#/, '').trim()).filter(Boolean)
      if (tags.join(' ') !== (d.tags ?? []).join(' ')) out.tags = tags
      return out
    },

    /** 仅存草稿：无副作用，后端只落 export/ */
    async saveDraft() {
      const d = pickDraft(this.data, this.channelId)
      if (!d || this.busy) return
      const ui = useUiStore()
      this.busy = 'draft'
      this.error = ''
      try {
        const res = await api.publishRunWork(this.runId, {
          channelId: d.channelId, confirmed: false, ...this.overrides(),
        })
        this.result = res
        const n = res.files?.length ?? 0
        ui.toast(n
          ? `${d.name}的素材包已存好：${n} 个文件，没有调用任何发布接口`
          : `${d.name}的素材包已存好（后端没回报文件清单）`, 'info')
      } catch (e) {
        this.error = (e as Error).message
        ui.toast(`存草稿失败：${this.error}`, 'err')
      } finally {
        this.busy = ''
      }
    },

    /**
     * 真投递：**不可逆**，所以先过人工确认，再带 confirmed=true 调后端。
     *
     * `media`：`'default'`（不填）= 按渠道默认形态（小红书图文、B 站成片）；
     * `'video'` = 这次发成片，走单独的 `/publish/video`。形态必须由**这次点击**决定并
     * 写进确认文案 —— 小红书里图文笔记和视频笔记是两种笔记，发错形态是撤不回来的。
     */
    async deliver(media: 'default' | 'video' = 'default') {
      const d = pickDraft(this.data, this.channelId)
      if (!d || this.busy) return
      const ui = useUiStore()
      const runs = useRunsStore()

      const wantVideo = media === 'video'
      const form = wantVideo ? '视频笔记' : (d.defaultMedia === 'video' ? '成片' : '图文笔记')
      const who = d.account ? `当前账号：${d.account}。` : ''
      const prev = this.data?.previous
      const again = prev
        ? `注意：这条运行已经投过一次（${prev.bvid || prev.url || '未知稿件'}），再发一次会重复投递。`
        : ''
      const ok = await ui.askConfirm({
        title: `把这篇作品发到${d.name}？`,
        text: `${who}这次发的是「${form}」，发出后不可撤销，${d.name}上会立刻公开可见。${again}`,
        okLabel: '确认发布',
        cancelLabel: '再想想',
        tone: 'warn',
      })
      if (!ok) return

      this.busy = wantVideo ? 'video' : 'publish'
      this.error = ''
      this._since = Date.now()
      this.elapsed = 0
      if (this._tick !== undefined) window.clearInterval(this._tick)
      this._tick = window.setInterval(() => { this.elapsed = Math.round((Date.now() - this._since) / 1000) }, 1000)
      try {
        const req = {
          channelId: d.channelId,
          confirmed: true,
          confirmAccount: d.account || undefined,
          ...this.overrides(),
        }
        const res = wantVideo
          ? await api.publishRunVideo(this.runId, req)
          : await api.publishRunWork(this.runId, req)
        this.result = res
        this.report(res, d.name)
        // 回执要落进作品库：刷新运行记录（后端已把回执并进总表并登记成产物）
        await runs.refresh(true)
      } catch (e) {
        this.error = (e as Error).message
        ui.toast(`没发出去：${this.error}`, 'err')
      } finally {
        if (this._tick !== undefined) { window.clearInterval(this._tick); this._tick = undefined }
        this.elapsed = 0
        this.busy = ''
      }
    },

    /**
     * 定时发布：**同样是不可逆的真实投递**（只是排到未来某个点自动发），所以与 deliver 一样
     * 先过人工确认，再把 scheduleAt 交给后端。`scheduleAt` 是 datetime-local 的值（本地时间）。
     */
    async schedule(scheduleAt: string) {
      const d = pickDraft(this.data, this.channelId)
      if (!d || this.busy) return
      const ui = useUiStore()
      const runs = useRunsStore()
      const when = scheduleAt.replace('T', ' ')
      const who = d.account ? `当前账号：${d.account}。` : ''
      const ok = await ui.askConfirm({
        title: `把这篇作品排到 ${when} 发到${d.name}？`,
        text: `${who}到点后${d.name}会自动发布，属于真实投递，发出后不可撤销。排期时间需在 1 小时之后、14 天以内。`,
        okLabel: '确认排期',
        cancelLabel: '再想想',
        tone: 'warn',
      })
      if (!ok) return

      this.busy = 'schedule'
      this.error = ''
      try {
        const res = await api.publishRunWork(this.runId, {
          channelId: d.channelId,
          confirmed: true,
          confirmAccount: d.account || undefined,
          // datetime-local 是本地时间，转成带时区的 ISO 交给后端（再转给 MCP）
          scheduleAt: new Date(scheduleAt).toISOString(),
          ...this.overrides(),
        })
        this.result = res
        if (res.status === 'blocked' || res.status === 'failed') this.report(res, d.name)
        else ui.toast(`${d.name}已排期到 ${when}，到点自动发布（回执已存）`, 'info', 9000)
        await runs.refresh(true)
      } catch (e) {
        this.error = (e as Error).message
        ui.toast(`排期失败：${this.error}`, 'err')
      } finally {
        this.busy = ''
      }
    },

    /** 把后端的结果原样说给人听：成功给链接，失败给原因，别让人猜 */
    report(res: RunPublishResult, name: string) {
      const ui = useUiStore()
      const where = res.url || res.remoteId
      if (res.status === 'published') {
        ui.toast(where ? `已发到${name}：${where}` : `已提交到${name}（后端没返回链接）`, 'info', 9000)
      } else if (res.status === 'draft') {
        ui.toast(`${name}：只存了草稿，没有调用发布接口`, 'info')
      } else if (res.status === 'blocked') {
        ui.toast(`${name}投不了：${res.error?.message || '渠道没就绪'}`, 'warn', 9000)
      } else {
        ui.toast(`${name}投递失败：${res.error?.message || '原因不明'}（素材包仍在本地）`, 'err', 9000)
      }
      for (const w of res.warnings ?? []) ui.toast(w, 'warn', 9000)
    },
  },
})
