const IPV4_RE = /\b(?:\d{1,3}\.){3}\d{1,3}\b/g;
const BRACKETED_IPV6_RE = /\[(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(?:%[0-9A-Za-z._-]+)?\]/g;
const UNBRACKETED_IPV6_RE = /(?<![0-9A-Za-z:])(?:(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}|(?:[0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4}){0,5}|(?:[0-9a-fA-F]{1,4}:){1,7}:|::(?:[0-9a-fA-F]{1,4}:){0,6}[0-9a-fA-F]{1,4})(?![0-9A-Za-z:])/g;

export function maskIpsInText(text: string | null | undefined, privacyMode: boolean): string {
  if (!text) return "";
  if (!privacyMode) return text;
  return text
    .replace(IPV4_RE, "•••.•••.•••.•••")
    .replace(BRACKETED_IPV6_RE, "[•••:•••]")
    .replace(UNBRACKETED_IPV6_RE, "•••:•••");
}
