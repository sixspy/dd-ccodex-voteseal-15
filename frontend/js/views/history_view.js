window.VSHistory = {
  data() { return { rows: [], err: "" }; },
  async mounted(){ await this.load(); },
  methods: {
    async load(){
      try{
        const base = await VSApi.timeline();
        const traces = (await VSApi.timelockContention()).map(t => ({
          kind: "contention",
          actor: t.actor,
          action: "enqueue.contended",
          target: `${t.lock_key} · 提案 ${t.proposal_id}`,
          detail: `${t.detail} · 持锁 ${t.holder || '-'} · 尝试 ${t.attempt_code}`,
          created_at: t.created_at
        }));
        this.rows = base.concat(traces).sort((a,b) => (b.created_at||0)-(a.created_at||0));
        this.err="";
      } catch(e){ this.err=e.message; }
    },
    fmt(ts){ return ts ? new Date(ts*1000).toLocaleString() : "-"; }
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="panel">
      <h2>议决时间线</h2>
      <p class="msg">排队抢锁段：争用痕迹单独成条（kind=contention），点名提案号、锁名与两路会话标识。</p>
      <div class="timeline">
        <div class="tl-item" v-for="(r,i) in rows" :key="i">
          <div class="tl-dot" :class="{bad: r.kind==='contention'}"></div>
          <div class="tl-body">
            <div class="t">{{ fmt(r.created_at) }} · {{ r.kind }} · {{ r.actor }}</div>
            <div>{{ r.action }} → {{ r.target }}</div>
            <div>{{ r.detail }}</div>
          </div>
        </div>
      </div>
    </div>
  </div>`
};
