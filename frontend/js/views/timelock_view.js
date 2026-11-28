window.VSTimelock = {
  data() {
    return {
      rows: [], traces: [], err: "", msg: "", busy: false,
      form: { code: "", proposal_id: 2, note: "" }
    };
  },
  async mounted(){ await this.load(); },
  methods: {
    async load(){
      try{
        this.rows = await VSApi.timelock();
        this.traces = await VSApi.timelockContention();
        this.err="";
      } catch(e){ this.err=e.message; }
    },
    async enqueue(){
      if (this.busy) return;
      this.busy = true; this.err=""; this.msg="";
      try{
        const r = await VSApi.enqueue(this.form);
        this.msg = `已入队：${r.code} · 提案 ${r.proposal_id} · ${r.status}`;
        await this.load();
      } catch(e){
        // 落败会话只留痕：明示「未入队」，绝不伪装成已排队成功
        this.err = `未入队 · ${e.message}`;
        await this.load();
      } finally { this.busy = false; }
    },
    async ready(id){ try{ await VSApi.markReady(id); await this.load(); } catch(e){ this.err=e.message; } },
    async cancel(id){ try{ await VSApi.cancelQueue(id); await this.load(); } catch(e){ this.err=e.message; } },
    fmt(ts){ return ts ? new Date(ts*1000).toLocaleString() : "-"; }
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="msg ok" v-if="msg">{{ msg }}</div>
    <div class="panel">
      <h2>入队时锁</h2>
      <div class="form-row">
        <div class="field"><label>编号</label><input v-model="form.code" /></div>
        <div class="field"><label>已通过提案 ID</label><input type="number" v-model.number="form.proposal_id" /></div>
      </div>
      <button class="btn" :disabled="busy" @click="enqueue">{{ busy ? '入队中…' : '入队' }}</button>
      <p class="msg">同提案只许一笔正式时锁；落败会话只在本页下方留痕，正式队列不增行。</p>
    </div>
    <div class="panel">
      <h2>时锁队列</h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>编号</th><th>提案</th><th>状态</th><th>ETA</th><th>对账</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="r in rows" :key="r.id">
              <td>{{ r.code }}</td><td>{{ r.proposal_id }}</td>
              <td><span class="tag" :class="r.status==='ready'?'ok':(r.status==='queued'?'warn':'')">{{ r.status }}</span></td>
              <td>{{ fmt(r.eta_at) }}</td>
              <td><span v-if="r.duplicate" class="tag bad">同提案双行</span><span v-else class="tag ok">单行</span></td>
              <td>
                <button class="btn ghost" v-if="r.status==='queued'" @click="ready(r.id)">标为可执行</button>
                <button class="btn ghost" v-if="['queued','ready'].includes(r.status)" @click="cancel(r.id)">取消</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
    <div class="panel">
      <h2>入队争用痕迹（落败会话）</h2>
      <p class="msg">只记落败会话；提案号 · 锁名 · 两路会话标识，正式时锁表零增。</p>
      <div class="table-wrap" v-if="traces.length">
        <table>
          <thead><tr><th>尝试编号</th><th>提案</th><th>锁名</th><th>落败会话</th><th>持锁会话</th><th>原因</th><th>时间</th></tr></thead>
          <tbody>
            <tr v-for="t in traces" :key="t.id">
              <td>{{ t.attempt_code }}</td><td>{{ t.proposal_id }}</td><td>{{ t.lock_key }}</td>
              <td>{{ t.actor }}</td><td>{{ t.holder || '-' }}</td><td>{{ t.detail }}</td>
              <td>{{ fmt(t.created_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="msg" v-else>暂无争用痕迹。</p>
    </div>
  </div>`
};
