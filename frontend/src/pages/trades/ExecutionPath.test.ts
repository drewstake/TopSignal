import { expect, it } from "vitest";
import { comparison } from "./executionComparison";

it("counts each close once and excludes gaps, a new delivery, a different account and superseded results", () => {
  const row = { account:1, trade:1, contract:"MNQ.H27", eligible:true, net:20, mae:-10, mfe:40 };
  expect(comparison([row, row, {...row, account:2}, {...row, contract:"MNQ.M27"}, {...row, trade:2},
    {...row, trade:2, eligible:false}, {...row, trade:3, mae:null}, {...row, trade:4, net:10}], 1, row.contract))
    .toEqual({count:2, excluded:2, net:15, mae:-10, mfe:40});
});
