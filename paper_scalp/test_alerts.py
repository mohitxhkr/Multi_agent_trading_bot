import time
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from . import alerts as a, demo as d
from src.delta_client import DeltaExchangeClient
from multiagent_team.execution_agent import ExecutionAgent
from multiagent_team.risk_gatekeeper import RiskGatekeeperAgent
from src.risk_manager import RiskManager


def ok(value):
    return dict(success=True,result=value)


@pytest.fixture
def case(monkeypatch,tmp_path):
    monkeypatch.setattr("multiagent_team.deterministic_safety_controller.SAFETY_AUDIT_LOG",
                        str(tmp_path/"audit.jsonl"))
    now = time.time()
    end = int(now)//300*300
    c = DeltaExchangeClient(base_url="https://cdn-ind.testnet.deltaex.org")
    c.environment = "testnet_india"
    c._products_cache = {"BTCUSD":dict(symbol="BTCUSD",id=84,tick_size=".1",contract_value=".001")}
    c._product_id_map = {"BTCUSD":84}
    c._cache_timestamp = now
    c.get_positions = Mock(return_value=ok([]))
    c.get_wallet_balances = Mock(return_value=ok([dict(asset_symbol="USD",balance=200,available_balance=200)]))
    c.get_ticker = Mock(return_value=ok(dict(mark_price=47000)))
    c.set_leverage = Mock(return_value=ok(dict(leverage=25)))
    book = dict(buy=[dict(price=47000,size=5)],sell=[dict(price=47001,size=5)],last_updated_at=now*1e6)
    def request(method,path,**kwargs):
        if path.endswith("/orders/leverage"):
            return ok(dict(leverage=25))
        if method=="POST":
            return ok({"id":45})
        return ok(book if "book" in path else [])
    c._request = Mock(side_effect=request)
    monkeypatch.setattr(d,"market",lambda s: (dict(bid=47000,ask=47001,asof=now*1e6,obi_ratio=0),[]))
    state = Mock()
    state.is_client_order_id_used.return_value = False
    rm = RiskManager(min_reward_to_risk=2)
    rm.check_circuit_breaker = Mock(return_value=dict(can_trade=True))
    o = SimpleNamespace(client=c,risk_manager=rm,risk_gatekeeper=RiskGatekeeperAgent(c,rm),
        execution_agent=ExecutionAgent(c,state,Mock()),telegram_bot=Mock(max_price_drift_pct=1),
        demo_safety=d.DemoSafety(rm,state),emergency_controller=Mock())
    o.emergency_controller.is_halted.return_value = (False,None)
    o.portfolio_monitor=Mock()
    o.portfolio_monitor.monitor_positions.return_value=dict(overall_status="HEALTHY",active_count=0,
        exchange_sync_status="SYNCHRONIZED",stale_data_status={"is_stale":False},
        protective_order_status={"all_protected":True})
    from tests.candle_fixtures import trend_snapshot
    o.regime_analyst=Mock()
    o.regime_analyst.scan_universe.return_value={"symbols_data":{
        s:dict(symbol=s,status="CONFIRMED",trend_snapshot=trend_snapshot("BEARISH"),_raw_candles_15m={},_raw_candles_1h={})
        for s in ("BTCUSD","ETHUSD")}}
    o._collect_news_sentiment_safe=Mock()
    o.exposure_coach=Mock()
    o.exposure_coach.evaluate_market_posture.return_value=dict(cash_priority=False,direction_bias="BOTH",
        posture="MODERATE_SELECTIVE",risk_multiplier=1,max_allowed_positions=2)
    o._check_exposure_posture_gate=Mock(return_value=None)
    o._is_counter_trend_direction=Mock(return_value=False)
    o.strategy_agent=Mock()
    o.strategy_agent.evaluate_demo_scalp.return_value=None
    o.time_machine=Mock()
    o.time_machine.simulate_demo_scalp.return_value=dict(passed=True,status="POSITIVE_SAMPLE",sample_size=25,win_rate_pct=44.,expected_value_r=.15)
    t = d.plan(o,"BTCUSD",dict(kind="regime_short",signal=end,sideways=True,atr=100),47010)
    a.qualify(o,t)
    return o,t


def test_bracket(case):
    o,t = case
    d.validate(o,t)
    assert not o.client.set_leverage.called
    d.submit(o,t,time.time()+60)
    posts = [x for x in o.client._request.call_args_list if x.args[0]=="POST"]
    assert len(posts)==1 and posts[0].kwargs["single_attempt"]
    p = posts[0].kwargs["payload"]
    assert p["post_only"] and p["size"]==1 and p["order_type"]=="limit_order"
    assert float(p["bracket_stop_loss_price"])==47135
    assert float(p["bracket_take_profit_price"])==46760


def test_eth_price_ticks(case):
    o,_=case
    o.client._products_cache["ETHUSD"]=dict(symbol="ETHUSD",id=1699,tick_size=".05",contract_value=".01")
    trade=d.plan(o,"ETHUSD",dict(kind="regime_short",signal=1800000000,sideways=True,atr=5),1556.95)
    assert trade["take_profit_price"]==1544.45
    assert trade["stop_loss_price"]==1563.20


@pytest.mark.parametrize("reason",["venue","halt","risk","safety","position","error","expiry","duplicate"])
def test_fail_closed(case,reason):
    o,t = case
    if reason=="venue":
        o.client.base_url="https://api.india.delta.exchange"
    if reason=="halt":
        o.emergency_controller.is_halted.return_value=(True,"paused")
    if reason=="risk":
        o.risk_gatekeeper.evaluate_candidate=Mock(return_value={"gate_decision":"REJECTED"})
    if reason=="safety":
        o.demo_safety.validate_and_issue_token=Mock(return_value={"passed":False})
    if reason=="position":
        o.client.get_positions.return_value=ok([dict(size=1)])
    if reason=="error":
        o.client.get_positions.return_value={"success":False}
    if reason=="duplicate":
        o.demo_safety.state_manager.is_client_order_id_used.return_value=True
    with pytest.raises(d.Blocked):
        d.submit(o,t,time.time()+(-1 if reason=="expiry" else 60))
    assert not any(x.args[0]=="POST" for x in o.client._request.call_args_list)


def test_callback():
    gate=a.Gate(Mock(chat_id="123",is_configured=True))
    item=dict(done=a.threading.Event(),confirmed=False,id=42,expires=time.time()+20)
    gate.pending["abc"]=item
    cb={"data":"sc29:yes:abc","from":{"id":333},"message":{"message_id":42,"chat":{"id":123}}}
    assert gate.callback(cb)=="Unauthorized"
    cb["from"]["id"]=123
    cb["message"]["message_id"]=43
    assert gate.callback(cb)=="Expired or handled"
    cb["message"]["message_id"]=42
    assert gate.callback(cb)=="Checking demo safety"
    assert gate.callback(cb)=="Expired or handled"
    item["done"].clear()
    cb["data"]="sc29:no:abc"
    assert gate.callback(cb)=="Rejected" and not item["confirmed"]
    item["done"].clear()
    item["expires"]=0
    assert gate.callback(cb)=="Expired or handled"


def test_no_approval(case):
    o,t=case
    gate=Mock()
    gate.request.return_value=False
    a.review(o,gate,t,time.time(),a.threading.Event())
    o.client.set_leverage.assert_not_called()
    o.client._request.assert_not_called()


def test_expired_order(case,monkeypatch):
    o,t=case
    c=o.client
    c.cancel_order=Mock(return_value=ok({}))
    monkeypatch.setattr(d,"orders",lambda c:[dict(client_order_id="sc29BTCUSD1700000100",
        side="sell",product_id=84,id=321)])
    assert "cancel requested" in d.reconcile(o)
    c.cancel_order.assert_called_once_with("BTCUSD",321)


@pytest.mark.parametrize("age,protected,owned", [(30,True,True),(1900,True,True),
                                                  (30,False,True),(1900,False,False)])
def test_exit(case,monkeypatch,age,protected,owned):
    o,t=case
    c=o.client
    pos=dict(product_symbol="BTCUSD",product_id=84,size=-1,entry_price=47010,mark_price=47010)
    c.get_positions.return_value=ok([pos])
    stamp=d.datetime.fromtimestamp(time.time()-age,d.datetime.now().astimezone().tzinfo).isoformat()
    c.get_fills=Mock(return_value=ok([dict(id=10,side="sell",size=1,order_id=22,
        price=47010,created_at=stamp)]))
    row=dict(id=22,side="sell",size=1,product_id=84,bracket_stop_loss_price=47135,
             bracket_take_profit_price=46760,client_order_id=t["client_order_id"] if owned else "other")
    c.get_order_history=Mock(return_value=ok([row]))
    children=[dict(product_id=84,side="buy",reduce_only=True,stop_order_type=k,stop_price=v,size=1)
              for k,v in (("stop_loss_order",47135),("take_profit_order",46760))]
    children[0].update(id=1,state='pending',order_type='market_order',stop_trigger_method='mark_price')
    monkeypatch.setattr(d,"orders",lambda c:children if protected else [])
    status=d.reconcile(o)
    if owned and (age>1800 or not protected):
        assert "exit requested" in status and c._request.call_args.kwargs["payload"]["reduce_only"]
    else:
        c._request.assert_not_called()


@pytest.mark.parametrize("pending",[False,True])
def test_other_symbol_uses_one_slot(case,monkeypatch,pending):
    o,t=case
    other=dict(product_symbol="ETHUSD",size=-1,side="sell")
    if pending:
        monkeypatch.setattr(d,"orders",lambda c:[other])
    else:
        o.client.get_positions.return_value=ok([other])
    assert d.validate(o,t)["valid"]
    other["product_symbol"]="BTCUSD"
    with pytest.raises(d.Blocked):
        d.validate(o,t)


def test_listener_to_bracket(case,monkeypatch):
    from src.telegram_bot import TelegramConfirmationBot
    monkeypatch.setattr(TelegramConfirmationBot,"_sync_update_offset",lambda self:None)
    bot=TelegramConfirmationBot(bot_token="test:offline",chat_id="123")
    bot.send_message=Mock(return_value=42)
    bot.edit_message_text=Mock()
    bot.answer_callback=Mock()
    gate=a.Gate(bot)
    bot.demo_scalp_callback=gate.callback
    o,t=case
    worker=a.threading.Thread(target=a.review,args=(o,gate,t,time.time(),a.threading.Event()),daemon=True)
    worker.start()
    for _ in range(100):
        if gate.pending:
            break
        time.sleep(.01)
    card = bot.send_message.call_args.args[0]
    for label in ("TRADE PROPOSAL", "29-minute scalp", "Execution · Delta India testnet", "🔴 SHORT", "📍", "🛑", "💼",
                  "29 minutes", "Monte Carlo", "Backtest Result · 90 Days", "Approve before"):
        assert label in card
    assert "⭐ Score" not in card
    assert "DEMO ONLY" not in card and "Experimental" not in card
    buttons = bot.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["✅ Confirm & Execute", "❌ Reject Trade"]
    data=bot.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    cb={"data":data,"id":"abc","from":{"id":123},"message":{"message_id":42,"chat":{"id":123}}}
    response=Mock()
    response.json.return_value={"ok":True,"result":[{"update_id":i,"callback_query":cb} for i in (1,2)]}
    monkeypatch.setattr("src.telegram_bot.telegram_request",response.json)
    bot.process_incoming_commands()
    worker.join(2)
    assert not worker.is_alive()
    assert len([x for x in o.client._request.call_args_list if x.args[0]=="POST"])==1
    assert not gate.pending

@pytest.fixture
def parent(case,monkeypatch):
    o,t=case
    c=o.client
    end=int(time.time())
    stamp=d.datetime.fromtimestamp(end-400,d.datetime.now().astimezone().tzinfo).isoformat()
    pos=dict(product_symbol="BTCUSD",product_id=84,size=-1,entry_price=47100)
    c.get_positions.return_value=ok([pos])
    c.get_fills=Mock(return_value=ok([dict(id=10,side="sell",size=1,order_id=22,
        price=47100,created_at=stamp)]))
    cid=f"sc29BTCUSD{end-500}"
    row=dict(id=22,side="sell",size=1,product_id=84,bracket_stop_loss_price=47300,
             bracket_take_profit_price=46700,client_order_id=cid)
    c.get_order_history=Mock(return_value=ok([row]))
    children=[dict(id=i,product_id=84,side="buy",reduce_only=True,stop_order_type=k,
                   stop_price=v,size=1)
              for i,(k,v) in enumerate((("stop_loss_order",47300),("take_profit_order",46700)),1)]
    children[0].update(state="pending",order_type="market_order",stop_trigger_method="mark_price")
    c.get_open_orders=Mock(return_value=ok(children))
    monkeypatch.setattr(d,"orders",lambda c:children)
    def edit(**kwargs):
        children[0]["stop_price"]=kwargs["stop_price"]
        return ok({})
    c.edit_order=Mock(side_effect=edit)
    o.risk_gatekeeper.register_execution("BTCUSD")
    return o,d.add_plan(c,t,end),children,pos


def test_add_and_recover(parent):
    o,t,children,pos=parent
    c=o.client
    assert t["entry_price"]==47000 and t["stop_loss_price"]==47150
    assert t["take_profit_price"]==46700
    d.validate(o,t)
    c.edit_order.assert_not_called()
    d.submit(o,t,time.time()+60)
    c.set_leverage.assert_not_called()
    posts=[x for x in c._request.call_args_list if x.args[0]=="POST"]
    assert len(posts)==1 and posts[0].kwargs["payload"]["time_in_force"]=="ioc"
    pos.update(size=-2,entry_price=47050,mark_price=47050)
    c.get_fills.return_value["result"].append(dict(id=11,side="sell",size=1,price=47000,
        order_id=23,created_at=d.datetime.now().astimezone().isoformat()))
    c.get_order_history.return_value["result"].append(dict(id=23,side="sell",size=1,
        product_id=84,client_order_id=t["client_order_id"]))
    for r in children:
        r["size"]=2
    assert "scaled, protected" in d.reconcile(o)
    assert d.owned_position(c,pos,"BTCUSD",children)["deadline"]==t["parent"]["deadline"]
    with pytest.raises(d.Blocked):
        d.parent_info(c,"BTCUSD")
    children[0]["size"]=1
    assert "exit requested" in d.reconcile(o)
    assert c._request.call_args.kwargs["payload"]["size"]==2
    assert c._request.call_args.kwargs["payload"]["reduce_only"]


@pytest.mark.parametrize("bad",["closed","loss","stop","expired","no_edit","replayed"])
def test_add_blocks(parent,bad):
    o,t,children,pos=parent
    c=o.client
    if bad=="closed":
        c.get_positions.return_value=ok([])
    if bad=="loss":
        c.get_ticker.return_value=ok({"mark_price":47222})
    if bad=="stop":
        children.clear()
    if bad=="expired":
        t["parent"]["deadline"]=0
    if bad=="no_edit":
        c.edit_order.side_effect=None
        c.edit_order.return_value=ok({})
    if bad=="replayed":
        c.get_order_history.return_value["result"].append(dict(id=43,client_order_id=t["client_order_id"]))
    with pytest.raises(d.Blocked):
        d.submit(o,t,time.time()+60)
    assert not any(x.args[0]=="POST" for x in c._request.call_args_list)


@pytest.mark.parametrize("gate",["portfolio","news","regime","cash","direction","strategy","historical",
                                 "data","risk_multiplier","budget"])
def test_veto_after_confirm_cannot_mutate(case,gate):
    o,t=case
    if gate=="portfolio":
        o.portfolio_monitor.monitor_positions.return_value["overall_status"]="UNKNOWN"
    if gate=="news":
        o.regime_analyst.scan_universe.return_value["symbols_data"]["BTCUSD"]["news_blocked"]=True
    if gate=="regime":
        o.regime_analyst.scan_universe.return_value["symbols_data"]["BTCUSD"]["status"]="INVALID"
    if gate=="cash":
        o.exposure_coach.evaluate_market_posture.return_value["cash_priority"]=True
    if gate=="direction":
        o._check_exposure_posture_gate.return_value=("DIRECTION_BIAS_VETO","longs only")
    if gate=="strategy":
        o.strategy_agent.evaluate_demo_scalp.return_value="BEAR_TRAP_VETO"
    if gate=="historical":
        o.time_machine.simulate_demo_scalp.return_value=dict(passed=False)
    if gate=="data":
        o.time_machine.simulate_demo_scalp.side_effect=ValueError("missing")
    if gate=="risk_multiplier":
        o.exposure_coach.evaluate_market_posture.return_value["risk_multiplier"]=0
    if gate=="budget":
        o.exposure_coach.evaluate_market_posture.return_value["max_allowed_positions"]=0
    with pytest.raises(d.Blocked):
        d.submit(o,t,time.time()+60)
    o.client.set_leverage.assert_not_called()
    assert not any(x.args[0]=="POST" for x in o.client._request.call_args_list)


def test_add_veto_before_edit(parent):
    o,t,_,_=parent
    o.time_machine.simulate_demo_scalp.return_value={"passed":False}
    with pytest.raises(d.Blocked):
        d.submit(o,t,time.time()+60)
    o.client.edit_order.assert_not_called()


def test_history_policy():
    from .history import assess
    def results(values):
        return assess([dict(normal_r=v-.1,net_r=v) for v in values])
    assert results([])["status"]=="INSUFFICIENT_DATA"
    assert results([-1]*4)["passed"]
    assert not results([-1]*5)["passed"]
    assert results([2,-1,-1,2,-1]*3)["passed"]
    assert not results([-.8,-.8,.05]*5)["passed"]
    with pytest.raises(ValueError):
        results([float("nan")])


def test_strategy_vetoes(case,monkeypatch):
    from multiagent_team.strategy_agent import StrategyAgent
    _,t=case
    agent=StrategyAgent(adaptive_learner=Mock())
    agent.adaptive_learner.get_pattern_adjustment.return_value={"can_trade":True}
    monkeypatch.setattr("paper_scalp.worker.signal",lambda *args:dict(kind="regime_short",sign=-1,sideways=True))
    assert agent.evaluate_demo_scalp({},t) is None
    assert agent.evaluate_demo_scalp({"liquidity":{"bear_trap_detected":True}},t)=="BEAR_TRAP_VETO"
    agent.adaptive_learner.get_pattern_adjustment.return_value={"can_trade":False}
    assert agent.evaluate_demo_scalp({},t)=="ADAPTIVE_LEARNING_VETO"


def test_closed_history_window(monkeypatch):
    from . import history
    from multiagent_team.time_machine_agent import TimeMachineAgent
    end=1800000000
    calls=[]
    def closed(symbol,start,until):
        calls.append((start,until))
        times=list(range(start,until,60))
        return dict(t=times,**{key:[v]*len(times) for key,v in
                                dict(o=100,c=100,h=101,l=99,v=100).items()})
    monkeypatch.setattr(history,"candles",closed)
    history.evidence.cache_clear()
    agent=TimeMachineAgent()
    for _ in range(2):
        assert agent.simulate_demo_scalp("BTCUSD",end,False)["sample_size"]==0
    assert len(calls)==3 and calls[0][0]==end-6000*60 and calls[-1][1]==end
    history.evidence.cache_clear()


def test_real_detector_replay_stop_priority():
    from .history import replay
    d={k:[] for k in "tohlcv"}
    for i in range(230):
        price=50000-i*2
        o,h,l,c,v=price,price+12,price-12,price-1,100
        if 180<=i<185:
            o,h,l,c,v=49640,49650,49400,49410,300
        if i in (185,186):
            o,h,l,c=49410,49412,49400,49410
        if i==187:
            o,h,l,c=49410,50000,48000,49410
        for key,val in zip("tohlcv",(1800000000+i*60,o,h,l,c,v)):
            d[key].append(val)
    rows=replay("BTCUSD",d)
    assert rows and rows[0]["reason"]=="stop"
    assert rows[0]["normal_r"]<rows[0]["net_r"]<=-1


def test_candidate_blocked_before_card(case,monkeypatch):
    o,t=case
    end=t["signal_end"]
    monkeypatch.setattr(a,"signal",lambda *args:dict(kind="regime_short",signal=end,sign=-1,
                         anchor=47000,atr=100,sideways=True))
    monkeypatch.setattr(a,"candles",lambda *args:dict(c=[47000],v=[45]))
    o.time_machine.simulate_demo_scalp.return_value=dict(passed=False,status="NEGATIVE_EDGE")
    with pytest.raises(d.Blocked,match="TIME_MACHINE_VETO"):
        a.candidate(o,"BTCUSD",end)
    o.client.set_leverage.assert_not_called()
    o.telegram_bot.send_message.assert_not_called()


@pytest.mark.parametrize("symbol", ["BTCUSD", "ETHUSD"])
@pytest.mark.parametrize("fault", ["missing", "stale", "opposing"])
def test_trend_change_after_approval_blocks_before_mutation(case, symbol, fault):
    o, trade = case
    trade["symbol"] = symbol
    raw = o.regime_analyst.scan_universe.return_value["symbols_data"][symbol]
    if fault == "missing":
        raw.pop("trend_snapshot")
    elif fault == "stale":
        raw["trend_snapshot"]["closes"][14400] -= 14400
    else:
        raw["trend_snapshot"].update({"1h": "BULLISH", "4h": "BULLISH"})
    with pytest.raises(d.Blocked, match="TREND"):
        d.submit(o, trade, time.time()+60)
    o.client.set_leverage.assert_not_called()
    assert not any(x.args[0] == "POST" for x in o.client._request.call_args_list)


def test_add_trend_reversal_blocks_before_stop_edit(parent):
    o, trade, _, _ = parent
    raw = o.regime_analyst.scan_universe.return_value["symbols_data"]["BTCUSD"]
    raw["trend_snapshot"]["1h"] = "BULLISH"
    with pytest.raises(d.Blocked, match="HIGHER_TIMEFRAME_CONFLICT"):
        d.submit(o, trade, time.time()+60)
    o.client.edit_order.assert_not_called()


@pytest.mark.parametrize("volatile,first,second", [(False,47030,46980),(True,47130,47020)])
def test_scalp_trailing_confirmed_levels(parent, volatile, first, second):
    o, trade, children, pos = parent
    c = o.client
    manager = o.trailing_stop_manager = Mock(demo_brackets={})
    manager._is_market_highly_volatile.return_value = volatile
    pos["mark_price"] = 46900
    d.reconcile(o)
    manager.notify_filled_levels.assert_called_once()
    c.edit_order.assert_not_called()
    pos["mark_price"] = 46850
    d.reconcile(o)
    manager._send_levels.assert_not_called()
    expected = first
    assert children[0]["stop_price"] == expected
    d.reconcile(o)
    manager._send_levels.assert_called_once()
    assert f"${expected:,.2f}" in manager._send_levels.call_args.args[0]
    assert "read only" in manager._send_levels.call_args.args[0]
    pos["mark_price"] = 46770
    d.reconcile(o)
    d.reconcile(o)
    assert children[0]["stop_price"] == second
    assert children[1]["stop_price"] == 46700
    assert manager._send_levels.call_count == manager.owner_alert.call_count == 2
    pos["mark_price"] = 46850
    d.reconcile(o)
    assert c.edit_order.call_count == 2
    assert d.owned_position(c,pos,"BTCUSD",children)["deadline"] == trade["parent"]["deadline"]


def test_failed_scalp_edit_never_broadcasts(parent):
    o, trade, children, pos = parent
    pos["mark_price"] = 46850
    manager = o.trailing_stop_manager = Mock(demo_brackets={})
    manager._is_market_highly_volatile.return_value = False
    o.client.edit_order.side_effect = None
    o.client.edit_order.return_value = {"success":False}
    d.reconcile(o)
    d.reconcile(o)
    manager._send_levels.assert_not_called()
    manager.owner_alert.assert_called_once()
    assert children[0]["stop_price"] == 47300


def test_eth_scalp_protects_combined_fill(monkeypatch):
    c = Mock()
    c.get_product_id.return_value = 9
    c.round_to_tick.side_effect = lambda symbol, price: round(price,2)
    manager = Mock()
    manager._is_market_highly_volatile.return_value = False
    info = dict(price=2010,initial_stop=2030,stop=2015,target=1970,qty=2,sl_id=7,deadline=time.time()+60)
    child = dict(id=7,product_id=9,side="buy",stop_order_type="stop_loss_order",reduce_only=True,
                 size=2,stop_price=2015)
    monkeypatch.setattr(d,"orders",lambda client:[child])
    c.edit_order.return_value=ok({})
    pos = dict(entry_price=2005,mark_price=1972,product_id=9,size=-2)
    c.get_positions.return_value = ok([pos])
    child.update(state="pending",order_type="market_order",stop_trigger_method="mark_price")
    c.get_open_orders.return_value = ok([child])
    c.edit_order.side_effect = lambda **kw: child.update(stop_price=kw["stop_price"]) or ok({})
    d._trail_scalp(c,manager,"ETHUSD",pos,info)
    c.edit_order.assert_called_once_with(order_id=7,symbol="ETHUSD",stop_price=1993)
    child["stop_price"] = 1990
    d._trail_scalp(c,manager,"ETHUSD",pos,info)
    assert c.edit_order.call_count == 1


def test_scalp_advances_tp_and_verifies_stop_ladder(parent):
    o, trade, children, pos = parent
    manager = o.trailing_stop_manager = Mock(demo_brackets={})
    manager._is_market_highly_volatile.return_value = False
    def edit(**kw):
        children[kw["order_id"]-1]["stop_price"] = kw["stop_price"]
        return ok({})
    o.client.edit_order.side_effect = edit
    def poll(r):
        pos["mark_price"] = 47100-r*200
        assert "protected" in d.reconcile(o)
    poll(1.6)
    for rung in range(2,6):
        poll(rung-.1)
        assert children[1]["stop_price"] == 47100-(rung+1)*200
        poll(rung)
        assert children[0]["stop_price"] == 47100-(rung-1)*200
        poll(rung)
        assert f"${children[0]['stop_price']:,.2f}" in manager._send_levels.call_args.args[0]
    assert o.client.edit_order.call_count == 9
    assert d.owned_position(o.client,pos,"BTCUSD",children)["deadline"] == trade["parent"]["deadline"]

@pytest.mark.parametrize("symbol,entry,tick,value,atr", [
    ("BTCUSD",46990,.1,.001,100), ("ETHUSD",1999,.05,.01,5)])
def test_long_approval_bracket_and_recovery(case, monkeypatch, symbol,entry,tick,value,atr):
    from tests.candle_fixtures import trend_snapshot
    from multiagent_team.strategy_agent import StrategyAgent
    o,old=case
    c=o.client
    now=time.time()
    pid=84 if symbol=="BTCUSD" else 1699
    c._products_cache[symbol]=dict(symbol=symbol,id=pid,tick_size=tick,contract_value=value,
        ui_config={"leverage_slider_values":[1,2,5,10,25,50,100]})
    c._product_id_map[symbol]=pid
    bid=entry+tick
    ask=entry+2*tick
    c.get_ticker.return_value=ok(dict(mark_price=bid))
    book=dict(buy=[dict(price=bid,size=5)],sell=[dict(price=ask,size=5)],last_updated_at=now*1e6)
    def request(method,path,**kwargs):
        if method=="POST":
            return ok({"id":45})
        return ok(book if "book" in path else [])
    c._request.side_effect=request
    monkeypatch.setattr(d,"market",lambda s:(dict(bid=bid,ask=ask,asof=now*1e6,obi_ratio=0),[]))
    raw=o.regime_analyst.scan_universe.return_value["symbols_data"][symbol]
    raw["trend_snapshot"]=trend_snapshot("BULLISH")
    raw["_raw_candles_5m"]=dict(t=[old["signal_end"]-i*300 for i in range(13,0,-1)],
        o=[entry]*13,h=[entry+1]*13,l=[entry-1]*13,c=[entry+.5]*13,v=[100]*13)
    setup=dict(kind="regime_long",sign=1,signal=old["signal_end"],sideways=False,atr=atr,close_location=.9)
    monkeypatch.setattr("paper_scalp.worker.signal",lambda *args:setup)
    learner=Mock()
    learner.get_pattern_adjustment.return_value={"can_trade":True}
    o.strategy_agent=StrategyAgent(adaptive_learner=learner,demo_costs=True)
    t=d.plan(o,symbol,setup,entry)
    assert t["side"]=="buy"
    assert t["take_profit_price"]-entry==pytest.approx(2*(entry-t["stop_loss_price"]))
    a.qualify(o,t)
    o.time_machine.simulate_demo_scalp.assert_called_with(symbol,setup["signal"],False,"buy")
    d.validate(o,t)
    assert not c.set_leverage.called
    d.submit(o,t,now+60)
    posts=[x.kwargs["payload"] for x in c._request.call_args_list if x.args[0]=="POST"]
    assert len(posts)==1 and posts[0]["side"]=="buy" and posts[0]["post_only"]
    assert float(posts[0]["bracket_stop_loss_price"])==t["stop_loss_price"]
    assert float(posts[0]["bracket_take_profit_price"])==t["take_profit_price"]
    assert o._scalp_intents[symbol]["side"]=="buy"
    pos=dict(product_symbol=symbol,product_id=pid,size=1,entry_price=entry)
    c.get_positions.return_value=ok([pos])
    fill=dict(id="a21931cf68244eed",side="buy",size=1,order_id=45,price=entry,
              created_at=d.datetime.fromtimestamp(now-90).astimezone().isoformat())
    c.get_fills=Mock(return_value=ok([fill]))
    c.get_order_history=Mock(return_value=ok([dict(posts[0],id=45)]))
    children=[dict(id=i,product_id=pid,side="sell",reduce_only=True,stop_order_type=k,
                   stop_price=v,size=1) for i,(k,v) in enumerate(
                   (("stop_loss_order",t["stop_loss_price"]),("take_profit_order",t["take_profit_price"])),1)]
    children[0].update(state="pending",order_type="market_order",stop_trigger_method="mark_price")
    c.get_open_orders=Mock(return_value=ok(children))
    monkeypatch.setattr(d,"orders",lambda c:children)
    manager=o.trailing_stop_manager=Mock(demo_brackets={})
    manager._is_market_highly_volatile.return_value=False
    def edit(**kw):
        children[kw["order_id"]-1]["stop_price"]=kw["stop_price"]
        return ok({})
    c.edit_order=Mock(side_effect=edit)
    risk=entry-t["stop_loss_price"]
    for r in (1.65,1.9,2.05,2.9,3.05,3.1):
        pos["mark_price"]=entry+r*risk
        assert "protected" in d.reconcile(o,symbol)
    assert children[0]["stop_price"]==pytest.approx(entry+2*risk)
    assert children[1]["stop_price"]==pytest.approx(entry+4*risk)
    assert "LONG" in manager._send_levels.call_args.args[0]
    fill["created_at"]=d.datetime.fromtimestamp(now-1900).astimezone().isoformat()
    assert "timeout exit" in d.reconcile(o,symbol)
    payload=c._request.call_args.kwargs["payload"]
    assert payload["side"]=="sell" and payload["reduce_only"]


@pytest.mark.parametrize("symbol",["BTCUSD","ETHUSD"])
def test_detector_mirrors_long_and_short(symbol):
    from .worker import scalp_signal
    bars=[dict(o=100+i,h=101+i,l=99+i,c=100+i,v=10,end=i*300) for i in range(36)]
    bars.append(dict(o=136,h=142,l=135,c=141,v=40,end=10800))
    assert scalp_signal(bars,symbol)["sign"]==1
    reflected=[dict(b,o=300-b["o"],h=300-b["l"],l=300-b["h"],c=300-b["c"]) for b in bars]
    assert scalp_signal(reflected,symbol)["sign"]==-1


def test_continuous_scanner_after_old_cutoff(case,monkeypatch):
    o,_=case
    o.telegram_bot.chat_id="123"
    o.telegram_bot.is_configured=True
    monkeypatch.setattr(a.time,"time",lambda:1900000000)
    monkeypatch.setenv("PAPER_SCALP_ALERTS","true")
    threads=Mock()
    monkeypatch.setattr(a.threading,"Thread",threads)
    o.trailing_stop_manager=Mock()
    o.state_manager=Mock()
    a.start(o)
    assert threads.call_count==3 and threads.call_args.kwargs["target"]==a.run

def test_long_add_requires_same_side_and_tightens_stop(parent):
    from tests.candle_fixtures import trend_snapshot
    o,old,children,pos=parent
    c=o.client
    pos.update(size=1,entry_price=46900)
    c.get_fills.return_value["result"][0].update(side="buy",price=46900)
    c.get_order_history.return_value["result"][0].update(
        side="buy",bracket_stop_loss_price=46700,bracket_take_profit_price=47300)
    for row,price in zip(children,(46700,47300)):
        row.update(side="sell",stop_price=price)
    o.regime_analyst.scan_universe.return_value["symbols_data"]["BTCUSD"]["trend_snapshot"]=trend_snapshot("BULLISH")
    now=int(time.time())
    base=d.plan(o,"BTCUSD",dict(kind="regime_long",sign=1,signal=old["signal_end"],
                               sideways=True,atr=100,close_location=.9),46990)
    with pytest.raises(d.Blocked,match="opposite add"):
        d.add_plan(c,dict(base,side="sell"),now)
    trade=d.add_plan(c,base,now)
    a.qualify(o,trade)
    d.validate(o,trade)
    d.submit(o,trade,time.time()+60)
    c.set_leverage.assert_not_called()
    posts=[x.kwargs["payload"] for x in c._request.call_args_list if x.args[0]=="POST"]
    assert len(posts)==1 and posts[0]["side"]=="buy" and posts[0]["time_in_force"]=="ioc"
    assert children[0]["stop_price"]==trade["stop_loss_price"]>46700


def test_crossed_scalp_never_announces_protection(parent):
    o, trade, children, pos = parent
    pos["mark_price"] = 47301
    manager = o.trailing_stop_manager = Mock(demo_brackets={})
    alarm = Mock()
    assert "unverified" in d.reconcile(o, on_unprotected=alarm)
    assert "STOP CROSSED" in alarm.call_args.args[0]
    manager._send_levels.assert_not_called()
    o.client.edit_order.assert_not_called()


def test_scalp_stale_readback_warns_owner(parent):
    o, trade, children, pos = parent
    pos["mark_price"] = 46850
    manager = o.trailing_stop_manager = Mock(demo_brackets={})
    manager._is_market_highly_volatile.return_value = False
    o.client.get_open_orders.return_value = ok([dict(row) for row in children])
    assert "unverified" in d.reconcile(o)
    manager.owner_alert.assert_called_once()
    manager._send_levels.assert_not_called()
    assert not vars(manager).get("_confirmed_trails")

@pytest.mark.parametrize("symbol,entry,tick,value,atr", [
    ("BTCUSD",47000,.1,.001,100), ("ETHUSD",2000,.05,.01,5)])
@pytest.mark.parametrize("sign", [-1,1])
def test_marketable_scalp_limit(case, monkeypatch, symbol, entry, tick, value, atr, sign):
    from tests.candle_fixtures import trend_snapshot
    o, old = case
    c = o.client
    pid = 84 if symbol == "BTCUSD" else 1699
    c._products_cache[symbol] = dict(symbol=symbol,id=pid,tick_size=tick,contract_value=value,
                                     ui_config={"leverage_slider_values":[1,2,5,10,25,50,100]})
    c._product_id_map[symbol] = pid
    now = time.time()
    bid = entry-tick if sign == 1 else entry
    ask = bid+tick
    c.get_ticker.return_value = ok(dict(mark_price=entry))
    book = dict(buy=[dict(price=bid,size=5)],sell=[dict(price=ask,size=5)],last_updated_at=now*1e6)
    def request(method,path,**kwargs):
        if method=="POST":
            return ok(dict(kwargs["payload"],id=45,state="closed",unfilled_size=0,average_fill_price=entry))
        return ok(book if "book" in path else [])
    c._request.side_effect = request
    monkeypatch.setattr(d,"market",lambda s:(dict(bid=bid,ask=ask,asof=now*1e6,obi_ratio=0),[]))
    raw = o.regime_analyst.scan_universe.return_value["symbols_data"][symbol]
    raw["trend_snapshot"] = trend_snapshot("BULLISH" if sign==1 else "BEARISH")
    raw["_raw_candles_5m"] = dict(t=[old["signal_end"]-i*300 for i in range(13,0,-1)],
        o=[entry]*13,h=[entry+1]*13,l=[entry-1]*13,c=[entry+sign*.5]*13,v=[100]*13)
    setup = dict(kind="regime_long" if sign==1 else "regime_short",sign=sign,
                 signal=old["signal_end"],sideways=False,atr=atr)
    t = d.plan(o,symbol,setup,entry)
    d.submit(o,t,now+60)
    post, = [x.kwargs["payload"] for x in c._request.call_args_list if x.args[0]=="POST"]
    assert post["order_type"]=="limit_order" and post["time_in_force"]=="ioc"
    assert not post.get("post_only") and float(post["limit_price"])==entry
    assert float(post["bracket_take_profit_price"])-entry == pytest.approx(
        2*(entry-float(post["bracket_stop_loss_price"])))
    assert "bracket_stop_loss_limit_price" not in post

@pytest.mark.parametrize("symbol,entry", [("BTCUSD",47000),("ETHUSD",1500)])
@pytest.mark.parametrize("sign",[-1,1])
def test_flow_veto_uses_live_depth_only(case,monkeypatch,symbol,entry,sign):
    from . import worker
    o,old=case
    now=time.time()*1e6
    def book(buy,sell):
        return dict(symbol=symbol,last_updated_at=now,buy=[dict(price=entry-.05,size=buy)],
                    sell=[dict(price=entry+.05,size=sell)])
    live=book(5,5)
    adverse=book(1,9) if sign==1 else book(9,1)
    monkeypatch.setattr(worker,"public",lambda path: live if "book" in path else [dict(timestamp=now)])
    monkeypatch.setattr(d,"market",worker.market)
    o.client.get_ticker.return_value=ok(dict(mark_price=entry))
    o.client.get_product_info=Mock(return_value=dict(taker_commission_rate=.0005))
    o.client._request.side_effect=lambda *a,**kw:ok(adverse)
    trade=dict(old,symbol=symbol,side="buy" if sign==1 else "sell",entry_price=entry,
               stop_loss_price=entry*(1-sign*.005),take_profit_price=entry*(1+sign*.01))
    _,flow,_,_=d.market_checks(o,trade)
    assert flow["order_book_imbalance"]["obi_ratio"]==0
    live=adverse
    o.client._request.side_effect=lambda *a,**kw:ok(book(5,5))
    with pytest.raises(d.Blocked,match="ORDER_FLOW_VETO"):
        d.market_checks(o,trade)
