function weekOfThursday(thursday: Date) {
  const year = thursday.getUTCFullYear();
  const week = Math.ceil(((thursday.getTime() - Date.UTC(year, 0, 1)) / 86400000 + 1) / 7);
  return { year, week, key: `${year}-W${String(week).padStart(2, '0')}` };
}

export function isoWeekKey(day: string): string {
  const thursday = new Date(`${day}T00:00:00Z`);
  thursday.setUTCDate(thursday.getUTCDate() + 3 - ((thursday.getUTCDay() + 6) % 7));
  return weekOfThursday(thursday).key;
}

function fmtDate(date: Date): string {
  return date.toISOString().slice(5, 10).replace('-', '/');
}

export function weekOptions(currentKey: string) {
  const [year, week] = currentKey.split('-W').map(Number);
  const jan4 = new Date(Date.UTC(year, 0, 4));
  const monday = new Date(Date.UTC(year, 0, 4 - ((jan4.getUTCDay() + 6) % 7) + (week - 1) * 7));
  return Array.from({ length: 53 }, (_, index) => {
    const mon = new Date(monday);
    mon.setUTCDate(mon.getUTCDate() - index * 7);
    const sun = new Date(mon);
    sun.setUTCDate(sun.getUTCDate() + 6);
    const thursday = new Date(mon);
    thursday.setUTCDate(thursday.getUTCDate() + 3);
    const { year: isoYear, week: isoWeek, key } = weekOfThursday(thursday);
    return { key, label: `${isoYear}年第${isoWeek}周 (${fmtDate(mon)} - ${fmtDate(sun)})` };
  });
}
