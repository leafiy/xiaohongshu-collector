// Runs inside `ego-browser nodejs` (ego lite). Python sends `const input = {...};`, this file, the
// site's file (xhs.js, weibo.js, instagram.js or x.js: its operations in OPS) and run.js, then reads the
// single `XHS_RESULT:<base64 JSON>` line printed at the end.
// Stop markers are built by concatenation so they never appear verbatim in echoed source.
const SPACE = input.space;
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const stop = (reason) => Error("XHS_STOP_" + reason);
let task = null;

async function spaceState() {
  const entry = (await listTaskSpaces()).find((s) => s.name === SPACE);
  return entry ? { id: entry.id, ownership: entry.ownership } : null;
}

// ego lite records who controls each task space. Work in ours only while ego lists it as the
// Agent's. Take it back from the user only on a request the user made in the console: `resume`
// for a space we handed off (login, verification), `claim` once the user agreed to give back a
// space they took over themselves.
async function openSpace() {
  const entry = await spaceState();
  if (!entry) return await taskSpace(SPACE);
  if (entry.ownership === "agent") return await taskSpace(entry.id);
  if (entry.ownership === "agentDelegatedToUser") {
    if (input.resume) return await takeOverTaskSpace(entry.id);
    throw stop("handed_off");
  }
  if (input.claim) return await claimTaskSpace(entry.id);
  throw stop("user_owned");
}

// ego lite names new tabs itself (p1, p2, ...), so newPage() cannot be asked for a given name:
// looking for a fixed name and calling newPage() when it is missing opens one more tab on every
// call once that tab was closed, until ego lite refuses to open more. Use the lowest-numbered
// tabs instead and close the rest. In a collector space the first shows search results, the
// second posts and author pages. After a claim no tab has a name yet: adopt the tabs the
// collector opened earlier, never the user's own, and leave the user's tabs open.
async function tabs(count) {
  const number = (label) => Number(String(label).replace(/\D/g, "")) || 0;
  const managed = async () => (await task.pages()).sort((a, b) => number(a.label) - number(b.label));
  let pages = await managed();
  if (pages.length < count) {
    const ours = (await task.tabs()).filter((t) => !t.label && t.openedBy === "agent");
    for (const t of ours.slice(0, count - pages.length)) await task.adopt(t.page);
    for (let i = (await managed()).length; i < count; i++) await task.newPage();
    pages = await managed();
    if (pages.length < count) throw Error("ego lite did not open the tabs the collector needs");
  }
  for (const page of pages.slice(count)) {
    try {
      await (page.openedBy === "agent" ? page.close() : task.release(page.label));
    } catch {
      // A tab that cannot be closed or released only costs one slot; keep going.
    }
  }
  return pages.slice(0, count);
}

async function handOff() {
  await task.handOff();
  return true;
}
