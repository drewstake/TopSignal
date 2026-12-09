// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { requestMultipart } from "../../lib/api";
import { NasdaqGexImport } from "./NasdaqGexImport";

vi.mock("../../lib/api",()=>({requestMultipart:vi.fn()}));
afterEach(()=>{cleanup();vi.resetAllMocks();});
it("previews the source file, invalidates changed metadata and confirms the reviewed revision", async ()=>{
  const saved=vi.fn();
  const result={id:"checked",source:"Trading-Commodity Guide",trade_date:"2026-12-08",stage:"unclassified",
    rows:15,duplicates:1,existing:false,issues:{},revisions:[],sample:[]};
  vi.mocked(requestMultipart).mockResolvedValue(result);
  render(<NasdaqGexImport onSaved={saved}/>);
  fireEvent.click(screen.getByText("Import daily options"));
  const field=screen.getByLabelText("NQ options CSV");
  const file=new File(["Date,Symbol,Expiry"],"chain.csv",{type:"text/csv"});
  fireEvent.change(field,{target:{files:[file]}});
  const form=field.closest("form")!;
  vi.spyOn(form,"reportValidity").mockReturnValue(true);
  fireEvent.submit(form);
  await screen.findByRole("button",{name:"Import this revision"});
  fireEvent.change(screen.getByLabelText("Source",{exact:true}),{target:{value:"Named export"}});
  expect(screen.queryByRole("button",{name:"Import this revision"})).toBeNull();
  fireEvent.submit(form);
  const confirm=await screen.findByRole("button",{name:"Import this revision"});
  vi.mocked(requestMultipart).mockResolvedValueOnce({duplicate:false});
  fireEvent.click(confirm);
  await waitFor(()=>expect(saved).toHaveBeenCalledTimes(1));
  const [path,options]=vi.mocked(requestMultipart).mock.calls.at(-1)!;
  expect(path).toMatch(/imports\/confirm$/);
  expect(options.formData.get("expected_id")).toBe("checked");
});
