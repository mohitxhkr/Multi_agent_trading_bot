from collections import Counter
import pytest
from paper_scalp.worker import inspect_tape, report, check_position, signal
from paper_scalp.worker import delayed_limit, daily, restore, save


def tick(at,price=50010,size=2,role="taker"):
    return dict(timestamp=at*1000000,price=price,size=size,buyer_role=role,symbol="BTCUSD")


def pending():
    return dict(seen=60,cursor=59,after=61,expiry=300,price=50000)


def test_print_must_cross_after_arrival_with_volume():
    p=pending()
    tape=[tick(58),tick(60),tick(61,50000),tick(62,role="maker"),tick(63,size=1)]
    assert inspect_tape("BTCUSD",p,tape,64)=="waiting"
    assert inspect_tape("BTCUSD",p,tape+[tick(65)],66)=="filled"
    assert p["minute"]==60 and p["filled"]==65


def test_interruptions_and_expired_orders():
    assert inspect_tape("BTCUSD",pending(),[tick(63)],64)=="gap"
    assert inspect_tape("BTCUSD",pending(),[tick(58)],80)=="gap"
    assert inspect_tape("BTCUSD",dict(pending(),seen=299,cursor=299),[tick(59),tick(300)],304)=="expired"


@pytest.mark.parametrize("symbol",["BTCUSD","ETHUSD"])
def test_same_exits_as_reference_after_realistic_fill(monkeypatch,symbol):
    data=dict(t=list(range(0,35*60,60)),v=[10]*35,**{k:[50000.]*35 for k in "ohlc"})
    s=dict(signal=0,anchor=50000,atr=100,sign=-1,kind="regime_short",sideways=True)
    price=delayed_limit(symbol,s,50000,10)
    data["h"][1]=price+10

    monkeypatch.setattr("paper_scalp.worker.candles",
                        lambda sym,a,b:{k:v[a//60:b//60] for k,v in data.items()})
    monkeypatch.setattr("paper_scalp.worker.time.time",lambda:900)
    assert check_position(symbol,s,dict(price=price,minute=60)) is None
    monkeypatch.setattr("paper_scalp.worker.time.time",lambda:1900)
    actual=check_position(symbol,s,dict(price=price,minute=60))
    assert actual['reason']=='timeout'
    assert actual["exit"]-actual["entry"]==1740
    assert actual["net_r"]>actual["normal_r"]


def test_gate_requires_finished_and_clean_intervals():
    rows=[dict(signal=i*86400,entry=i*86400,exit=i*86400+60,
               net_r=1 if i%3 else -.1,normal_r=0,stress_r=.4,gross_r=1) for i in range(30)]
    assert report(rows,0,Counter(),True)["passes"]
    assert not report(rows,0,Counter(),False)["passes"]
    assert not report(rows,0,Counter(gap=1),True)["passes"]
    assert not report([],0,Counter(),True)["passes"]


def test_detector_reads_only_completed_bars(monkeypatch):
    def candles(sym,start,end):
        assert end==11100 and start==0
        d=dict(t=list(range(start,end,60)),v=[10]*185,o=[100.]*185,
               c=[100.]*185,h=[100.5]*185,l=[99.5]*185)
        d["h"][-1]=104
        d["c"][-1]=99
        d["l"][-1]=98
        d["v"][-1]=300
        return d
    monkeypatch.setattr("paper_scalp.worker.candles",candles)
    assert signal("BTCUSD",11100)["kind"]=="regime_short"

def test_restart_no_duplicate_trade(tmp_path):
    path=tmp_path/"BTCUSD.json"
    assert restore(path,300)==(Counter(),[],300,None,None)
    save(path,dict(start=300,counts=dict(scans=1),cursor=600,rows=[],active=None,pending=True,reported=None))
    counts,rows,cursor,active,reported=restore(path,300)
    assert cursor==600 and counts["gap"]==1 and not rows and active is None
    with pytest.raises(ValueError):
        restore(path,900)


def test_daily_includes_empty_ist_days():
    row=dict(exit=66600,entry=66540,net_r=1,normal_r=.5,gross_r=1.1,stress_r=.7)
    dates=daily([row],0,86400)
    assert dates["1970-01-01"]["trades"]==0
    assert dates["1970-01-02"]["net_r"]==1


def test_worker_restarts_after_completion(tmp_path,monkeypatch):
    from paper_scalp import worker
    monkeypatch.setattr(worker,"FOLDER",tmp_path)
    monkeypatch.setattr(worker,"COUNT",1)
    monkeypatch.setattr(worker,"market",lambda symbol:({},[]))
    monkeypatch.setattr(worker,"signal",lambda symbol,end:None)
    monkeypatch.setattr(worker.time,"time",lambda:304)
    worker.worker("ETHUSD",300)
    worker.worker("ETHUSD",300)
    state=worker.json.loads((tmp_path/"ETHUSD.json").read_text())
    assert state["done"] and state["counts"]=={"scans":1,"no_signal":1}
