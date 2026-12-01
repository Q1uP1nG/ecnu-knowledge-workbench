export const clone = value => JSON.parse(JSON.stringify(value));
export const blankList = () => ({ total: 0, items: [] });
export const compare = (left, right) => JSON.stringify(left ?? null) === JSON.stringify(right ?? null);
