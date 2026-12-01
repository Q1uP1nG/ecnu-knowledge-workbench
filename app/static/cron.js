export const weekdays = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

export function readCron(value) {
  const match = /^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+(\*|[0-7])$/.exec(value.trim());
  if (!match || Number(match[1]) > 59 || Number(match[2]) > 23) return null;
  const [, minute, hour, weekday] = match;
  return {
    frequency: weekday === "*" ? "daily" : "weekly",
    weekday: weekday === "*" ? 1 : Number(weekday) % 7,
    time: [hour, minute].map(part => part.padStart(2, "0")).join(":"),
  };
}

export function cronLabel(value) {
  const schedule = readCron(value);
  if (!schedule) return "自定义";
  return (schedule.frequency === "daily" ? "每天" : "每" + weekdays[schedule.weekday]) + " " + schedule.time;
}

export function writeCron({ frequency, weekday, time }) {
  if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time)) throw new Error("请选择有效时间");
  const [hour, minute] = time.split(":").map(Number);
  return `${minute} ${hour} * * ${frequency === "daily" ? "*" : weekday}`;
}
