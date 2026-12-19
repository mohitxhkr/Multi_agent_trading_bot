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
    c.set_leverage = Mock(return_value=ok(dict(leverage=10)))
    book = dict(buy=[dict(price=47000,size=5)],sell=[dict(price=47001,size=5)],last_updated_at=now*1e6)
    def request(method,path,**kwargs):
        if method=="POST":
            return ok({"id":45})
        return ok(book if "book" in path else [])
    c._request = Mock(side_effect=request)
    monkeypatch.setattr(d,"market",lambda s: (dict(bid=47000,ask=47001,asof=now*1e6),[]))
    state = Mock()
    state.is_client_order_id_used.return_value = False
    rm = RiskManager(min_reward_to_risk=2)
    rm.check_circuit_breaker = Mock(return_value=dict(can_trade=True))
    o = SimpleNamespace(client=c,risk_manager=rm,risk_gatekeeper=RiskGatekeeperAgent(c,rm),
        execution_agent=ExecutionAgent(c,state,Mock()),telegram_bot=Mock(max_price_drift_pct=1),
        demo_safety=d.DemoSafety(rm,state),emergency_controller=Mock())
    o.emergency_controller.is_halted.return_value = (False,None)
    t = d.plan(o,"BTCUSD",dict(kind="regime_short",signal=end,sideways=True,atr=100),47010)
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
    pos=dict(product_symbol="BTCUSD",product_id=84,size=-1,entry_price=47010)
    c.get_positions.return_value=ok([pos])
    stamp=d.datetime.fromtimestamp(time.time()-age,d.datetime.now().astimezone().tzinfo).isoformat()
    c.get_fills=Mock(return_value=ok([dict(id=10,side="sell",size=1,order_id=22,
        price=47010,created_at=stamp)]))
    row=dict(id=22,side="sell",size=1,product_id=84,bracket_stop_loss_price=47135,
             bracket_take_profit_price=46760,client_order_id=t["client_order_id"] if owned else "other")
    c.get_order_history=Mock(return_value=ok([row]))
    children=[dict(product_id=84,side="buy",reduce_only=True,stop_order_type=k,stop_price=v,size=1)
              for k,v in (("stop_loss_order",47135),("take_profit_order",46760))]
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
    data=bot.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    cb={"data":data,"id":"abc","from":{"id":123},"message":{"message_id":42,"chat":{"id":123}}}
    response=Mock()
    response.json.return_value={"ok":True,"result":[{"update_id":i,"callback_query":cb} for i in (1,2)]}
    monkeypatch.setattr("src.telegram_bot.requests.get",Mock(return_value=response))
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
    row=dict(id=22,side="sell",size=1,product_id=84,bracket_stop_loss_price=47225,
             bracket_take_profit_price=46850,client_order_id=cid)
    c.get_order_history=Mock(return_value=ok([row]))
    children=[dict(id=i,product_id=84,side="buy",reduce_only=True,stop_order_type=k,
                   stop_price=v,size=1)
              for i,(k,v) in enumerate((("stop_loss_order",47225),("take_profit_order",46850)),1)]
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
    assert t["entry_price"]==47000 and t["stop_loss_price"]==47075
    assert t["take_profit_price"]==46850
    d.validate(o,t)
    c.edit_order.assert_not_called()
    d.submit(o,t,time.time()+60)
    c.set_leverage.assert_not_called()
    posts=[x for x in c._request.call_args_list if x.args[0]=="POST"]
    assert len(posts)==1 and posts[0].kwargs["payload"]["time_in_force"]=="ioc"
    pos.update(size=-2,entry_price=47050)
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
