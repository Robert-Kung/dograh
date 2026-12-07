/**
 * r3b-closed-greeting: "play then hang up" with no closed-hours text is
 * refused at publish (closed_greeting_problems); say so while editing.
 */
export function closedActionHint(values: Record<string, unknown>): string | null {
    if (values.closed_action !== "hangup") return null;
    const text = values.closed_greeting;
    if (typeof text === "string" && text.trim() !== "") return null;
    return "播完掛斷需要填打烊開場文字，否則發布會被拒";
}
