/**
 * Parser for Grill-with-Docs interview questions and human replies.
 */

export function parseActiveGrillQuestion(question, reply, activeInterview) {
  if (!question) {
    if (!activeInterview) return null;
    return {
      questionText: activeInterview.question || "Technical Decision Required",
      options: activeInterview.options || [],
      contextText: activeInterview.context || "",
      hasReplied: false
    };
  }

  const body = question.body || "";
  // Extract Question
  let questionText = "";
  const qMatch = body.match(/\*\*Question:\*\*\s*(.+?)(?=\n\s*[-*0-9]|\n\*\*|$)/s);
  if (qMatch) {
    questionText = qMatch[1].trim();
  } else {
    const lines = body.split("\n");
    const qLine = lines.find(
      (l) => l.toLowerCase().includes("question:") || l.startsWith("###")
    );
    questionText = qLine
      ? qLine.replace(/^###\s*|^\*\*Question:\*\*\s*/i, "").trim()
      : "Technical & Architectural Decision Required";
  }

  // Extract Options with full multiline markdown content
  const options = [];
  const optionHeaderRegex =
    /(?:^|\n)(?:[-*]\s*(?:\[[\sXx]?\]\s*)?|\d+\.\s*)\*\*Option\s+([A-Z0-9]+):\*\*\s*/gi;
  const matches = [];
  let m;
  while ((m = optionHeaderRegex.exec(body)) !== null) {
    matches.push({ id: m[1].trim(), index: m.index, headerEnd: m.index + m[0].length });
  }

  // Documentation context index limit
  const docContextIdx = body.search(/\n\s*\*\*Documentation Context:\*\*/i);
  const endLimit = docContextIdx !== -1 ? docContextIdx : body.length;

  if (matches.length > 0) {
    matches.forEach((cur, idx) => {
      const nextStart = idx + 1 < matches.length ? matches[idx + 1].index : endLimit;
      const rawChunk = body.slice(cur.headerEnd, nextStart).trim();
      const lines = rawChunk.split("\n");
      const firstLine = lines[0].trim();
      const isRecommended = rawChunk.includes("(Recommended)") || firstLine.includes("(Recommended)");

      options.push({
        id: cur.id,
        key: `Option ${cur.id}`,
        label: `Option ${cur.id}: ${firstLine.replace(/\(Recommended\)/i, "").trim()}`,
        details: firstLine,
        content: rawChunk,
        isRecommended
      });
    });
  } else {
    // Fallback extraction if bold formatting differs
    const fallbackRegex =
      /(?:[-*]\s*|\d+\.\s*)Option\s+([A-Z0-9]+)[:\s-]+([^\n]+)/gi;
    let fbMatch;
    while ((fbMatch = fallbackRegex.exec(body)) !== null) {
      options.push({
        id: fbMatch[1].trim(),
        key: `Option ${fbMatch[1].trim()}`,
        label: `Option ${fbMatch[1].trim()}: ${fbMatch[2].trim()}`,
        details: fbMatch[2].trim(),
        content: fbMatch[2].trim(),
        isRecommended: fbMatch[2].includes("(Recommended)")
      });
    }
  }

  // Extract documentation context
  const ctxMatch = body.match(
    /\*\*Documentation Context:\*\*\s*(.+?)(?=\n\n|$)/s
  );
  return {
    questionText,
    options,
    contextText: ctxMatch ? ctxMatch[1].trim() : "",
    hasReplied: Boolean(reply),
    lastReply: reply?.body ?? null
  };
}
