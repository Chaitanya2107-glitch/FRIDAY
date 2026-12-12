export function nativeCommand(text: string, integrated: boolean, fromSlash: boolean): boolean {
  const value = text.trim();
  if (!/^(?:open|proj|settings)(?:\s|$)/i.test(value)) return false;
  if (!integrated) return true;
  return fromSlash || /^proj(?:\s|$)/i.test(value) || value.toLowerCase() === 'settings';
}

export function activityCommand(text: string): { text: string; timeline: boolean } | undefined {
  const value = text.trim().replace(/^\/+/, '').replace(/\s+/g, ' ').trimStart().replace(/[ ?.!]+$/, '')
    .replace(/^(?:(?:hey |ok(?:ay)? )?friday[,\s]+|please )+/i, '').replace(/^\/+/, '');
  if (/^(?:reconstruct|what was i (?:doing|working on))(?:\s|$)/i.test(value)) return { text: value, timeline: true };
  if (/^(?:wipe-range(?:\s|$)|(?:activity logging (?:on|off|status)|(?:pause|resume) logging|why activity (?:timeline|logging)|why did you mark that as focus)$)/i.test(value))
    return { text: value, timeline: false };
}
