
// Last part of every page script: run the operation Python asked for.
const operations = { ...OPS, handoff: handOff, space: spaceState };
if (!operations[input.op]) throw Error("unknown operation: " + input.op);
if (input.op !== "space") task = await openSpace();
const result = await operations[input.op]();
console.log("XHS_RESULT:" + Buffer.from(JSON.stringify(result ?? null)).toString("base64"));
