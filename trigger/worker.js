// Cloudflare Worker: 每 15 分钟触发 rboyy/moments 的 sync workflow
// 部署：绑定密钥 GH_TOKEN（GitHub 细粒度 PAT：rboyy/moments，Actions: Read and write）
// 定时：Cron Trigger "3,18,33,48 * * * *"（UTC，避开整点）
export default {
  async scheduled(event, env, ctx) {
    const res = await fetch(
      "https://api.github.com/repos/rboyy/moments/actions/workflows/sync.yml/dispatches",
      {
        method: "POST",
        headers: {
          Authorization: "Bearer " + env.GH_TOKEN,
          Accept: "application/vnd.github+json",
          "User-Agent": "moments-sync",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: "main" }),
      }
    );
    console.log("dispatch", res.status, await res.text());
  },
};
