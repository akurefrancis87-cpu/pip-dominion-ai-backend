//+------------------------------------------------------------------+
//| Pip Dominion AI - Tick Scalper (Independent Mode)                 |
//| Initial demo-first research build. Not a profit guarantee.        |
//+------------------------------------------------------------------+
#property strict
#property version   "0.10"
#property description "Independent M1 tick-momentum scalper for XAUUSD and BTCUSD."

#include <Trade/Trade.mqh>
CTrade trade;

input string InpGoldSymbol       = "XAUUSD";   // Broker symbol; edit for suffixes, e.g. XAUUSDm
input string InpBitcoinSymbol    = "BTCUSD";   // Broker symbol; edit for suffixes, e.g. BTCUSD.a
input bool   InpTradeGold        = true;
input bool   InpTradeBitcoin     = true;
input ENUM_TIMEFRAMES InpSignalTF = PERIOD_M1;
input double InpRiskPercent      = 0.25;       // Risk per trade (% of equity)
input double InpMaxLot           = 0.10;       // Hard lot cap
input double InpATRStopMultiple  = 1.50;
input double InpRewardRisk       = 1.20;
input double InpMaxSpreadATR     = 0.15;       // Reject if spread exceeds this fraction of ATR
input double InpMinTickMoveATR   = 0.035;      // Minimum latest tick movement as ATR fraction
input double InpTickVolumeFactor = 1.05;       // Last closed bar volume vs average prior bars
input int    InpFastEMA           = 8;
input int    InpSlowEMA           = 21;
input int    InpATRPeriod         = 14;
input int    InpCooldownSeconds   = 45;
input int    InpMaxPositionsTotal = 2;         // Across this EA's symbols
input double InpDailyLossLimitPct = 3.0;       // Stop opening trades after daily equity loss
input double InpBasketTakeProfit  = 1.00;      // Account-currency profit per symbol; 0 disables
input ulong  InpMagic             = 26122501;
input int    InpDeviationPoints   = 30;
input bool   InpAllowNewEntries   = false;     // Must be deliberately enabled after demo review

struct SymbolState
{
   string name;
   int atrHandle;
   int fastHandle;
   int slowHandle;
   double lastMid;
   datetime lastEntry;
};

SymbolState states[2];
double dayStartEquity = 0.0;
int dayOfYear = -1;
bool dailyStop = false;

string ResolveBrokerSymbol(const string requested)
{
   if(SymbolSelect(requested, true)) return requested;
   int total = SymbolsTotal(true);
   for(int i=0; i<total; i++)
   {
      string candidate = SymbolName(i, true);
      if(StringFind(candidate, requested) == 0 && SymbolSelect(candidate, true))
         return candidate;
   }
   return requested;
}

bool InitSymbol(const int index, const string requested)
{
   states[index].name = ResolveBrokerSymbol(requested);
   if(!SymbolSelect(states[index].name, true))
   {
      Print("Pip Dominion: cannot select symbol ", states[index].name,
            ". Check broker symbol name and Market Watch.");
      return false;
   }
   states[index].atrHandle = iATR(states[index].name, InpSignalTF, InpATRPeriod);
   states[index].fastHandle = iMA(states[index].name, InpSignalTF, InpFastEMA, 0, MODE_EMA, PRICE_CLOSE);
   states[index].slowHandle = iMA(states[index].name, InpSignalTF, InpSlowEMA, 0, MODE_EMA, PRICE_CLOSE);
   states[index].lastMid = 0.0;
   states[index].lastEntry = 0;
   if(states[index].atrHandle == INVALID_HANDLE ||
      states[index].fastHandle == INVALID_HANDLE ||
      states[index].slowHandle == INVALID_HANDLE)
   {
      Print("Pip Dominion: indicator initialization failed for ", states[index].name);
      return false;
   }
   Print("Pip Dominion initialized: ", states[index].name);
   return true;
}

double NormalizeVolume(const string symbol, double volume)
{
   double vmin = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
   double vmax = MathMin(SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX), InpMaxLot);
   double step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   if(step <= 0 || vmax < vmin) return 0.0;
   volume = MathMin(vmax, MathMax(vmin, MathFloor(volume / step) * step));
   int digits = 2;
   if(step >= 1.0) digits = 0;
   else if(step >= 0.1) digits = 1;
   else if(step >= 0.01) digits = 2;
   else digits = 3;
   return NormalizeDouble(volume, digits);
}

double CalculateRiskVolume(const string symbol, const ENUM_ORDER_TYPE orderType,
                           const double entry, const double stop)
{
   double riskMoney = AccountInfoDouble(ACCOUNT_EQUITY) * InpRiskPercent / 100.0;
   double oneLotResult = 0.0;
   if(riskMoney <= 0 ||
      !OrderCalcProfit(orderType, symbol, 1.0, entry, stop, oneLotResult))
      return 0.0;
   double lossPerLot = MathAbs(oneLotResult);
   if(lossPerLot <= 0) return 0.0;
   return NormalizeVolume(symbol, riskMoney / lossPerLot);
}

int CountOurPositions()
{
   int count = 0;
   for(int i=PositionsTotal()-1; i>=0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) == InpMagic)
         count++;
   }
   return count;
}

bool HasOurPosition(const string symbol)
{
   for(int i=PositionsTotal()-1; i>=0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) == symbol &&
         (ulong)PositionGetInteger(POSITION_MAGIC) == InpMagic)
         return true;
   }
   return false;
}

void ManageBasket(const string symbol)
{
   if(InpBasketTakeProfit <= 0) return;
   double basket = 0.0;
   bool found = false;
   for(int i=PositionsTotal()-1; i>=0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) == symbol &&
         (ulong)PositionGetInteger(POSITION_MAGIC) == InpMagic)
      {
         basket += PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
         found = true;
      }
   }
   if(found && basket >= InpBasketTakeProfit)
   {
      for(int i=PositionsTotal()-1; i>=0; i--)
      {
         ulong ticket = PositionGetTicket(i);
         if(ticket == 0) continue;
         if(PositionGetString(POSITION_SYMBOL) == symbol &&
            (ulong)PositionGetInteger(POSITION_MAGIC) == InpMagic)
            trade.PositionClose(ticket);
      }
   }
}

void RefreshDailyRisk()
{
   MqlDateTime now;
   TimeToStruct(TimeCurrent(), now);
   if(now.day_of_year != dayOfYear)
   {
      dayOfYear = now.day_of_year;
      dayStartEquity = AccountInfoDouble(ACCOUNT_EQUITY);
      dailyStop = false;
   }
   if(dayStartEquity > 0 && InpDailyLossLimitPct > 0)
   {
      double lossPct = (dayStartEquity - AccountInfoDouble(ACCOUNT_EQUITY))
                       / dayStartEquity * 100.0;
      if(lossPct >= InpDailyLossLimitPct) dailyStop = true;
   }
}

bool ReadIndicators(const int index, double &atr, double &fast, double &slow)
{
   double a[], f[], s[];
   ArrayResize(a, 2); ArrayResize(f, 2); ArrayResize(s, 2);
   ArraySetAsSeries(a, true);
   ArraySetAsSeries(f, true);
   ArraySetAsSeries(s, true);
   if(CopyBuffer(states[index].atrHandle, 0, 0, 2, a) < 2 ||
      CopyBuffer(states[index].fastHandle, 0, 0, 2, f) < 2 ||
      CopyBuffer(states[index].slowHandle, 0, 0, 2, s) < 2)
      return false;
   atr = a[0]; fast = f[0]; slow = s[0];
   return (atr > 0 && fast > 0 && slow > 0);
}

bool VolumeConfirmed(const string symbol)
{
   MqlRates rates[];
   ArraySetAsSeries(rates, true);
   if(CopyRates(symbol, InpSignalTF, 1, 11, rates) < 11) return false;
   double average = 0.0;
   for(int i=1; i<11; i++) average += (double)rates[i].tick_volume;
   average /= 10.0;
   if(average <= 0) return false;
   return ((double)rates[0].tick_volume >= average * InpTickVolumeFactor);
}

void EvaluateSymbol(const int index, const bool enabled)
{
   if(!enabled) return;
   string symbol = states[index].name;
   MqlTick tick;
   if(!SymbolInfoTick(symbol, tick) || tick.bid <= 0 || tick.ask <= tick.bid) return;

   ManageBasket(symbol);
   double atr, fast, slow;
   if(!ReadIndicators(index, atr, fast, slow)) return;

   double spread = tick.ask - tick.bid;
   if(spread > atr * InpMaxSpreadATR) return;

   double mid = (tick.bid + tick.ask) * 0.5;
   double movement = (states[index].lastMid > 0) ? mid - states[index].lastMid : 0.0;
   states[index].lastMid = mid;

   if(!InpAllowNewEntries || dailyStop) return;
   if(TimeCurrent() - states[index].lastEntry < InpCooldownSeconds) return;
   if(CountOurPositions() >= InpMaxPositionsTotal || HasOurPosition(symbol)) return;
   if(!VolumeConfirmed(symbol)) return;
   if(MathAbs(movement) < atr * InpMinTickMoveATR) return;

   MqlRates bars[];
   ArraySetAsSeries(bars, true);
   if(CopyRates(symbol, InpSignalTF, 0, 3, bars) < 3) return;

   bool bullish = fast > slow && bars[1].close > bars[1].open && movement > 0;
   bool bearish = fast < slow && bars[1].close < bars[1].open && movement < 0;
   if(!bullish && !bearish) return;

   ENUM_ORDER_TYPE orderType = bullish ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   double entry = bullish ? tick.ask : tick.bid;
   double stopDistance = MathMax(atr * InpATRStopMultiple,
                                 (double)SymbolInfoInteger(symbol, SYMBOL_TRADE_STOPS_LEVEL)
                                 * SymbolInfoDouble(symbol, SYMBOL_POINT));
   double sl = bullish ? entry - stopDistance : entry + stopDistance;
   double tpDistance = stopDistance * InpRewardRisk;
   double tp = bullish ? entry + tpDistance : entry - tpDistance;
   int digits = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
   sl = NormalizeDouble(sl, digits);
   tp = NormalizeDouble(tp, digits);

   double volume = CalculateRiskVolume(symbol, orderType, entry, sl);
   if(volume <= 0) return;

   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(InpDeviationPoints);
   trade.SetTypeFillingBySymbol(symbol);

   bool sent = bullish
      ? trade.Buy(volume, symbol, 0.0, sl, tp, "Pip Dominion TickScalp BUY")
      : trade.Sell(volume, symbol, 0.0, sl, tp, "Pip Dominion TickScalp SELL");

   if(sent && (trade.ResultRetcode() == TRADE_RETCODE_DONE ||
               trade.ResultRetcode() == TRADE_RETCODE_PLACED))
   {
      states[index].lastEntry = TimeCurrent();
      Print("Pip Dominion entry accepted: ", symbol, " ",
            bullish ? "BUY" : "SELL", " volume=", volume,
            " SL=", sl, " TP=", tp);
   }
   else
      Print("Pip Dominion order rejected: ", symbol, " retcode=",
            trade.ResultRetcode(), " ", trade.ResultRetcodeDescription());
}

int OnInit()
{
   for(int i=0; i<2; i++)
   {
      states[i].atrHandle = INVALID_HANDLE;
      states[i].fastHandle = INVALID_HANDLE;
      states[i].slowHandle = INVALID_HANDLE;
   }
   if(InpRiskPercent <= 0 || InpRiskPercent > 1.0 ||
      InpMaxLot <= 0 || InpATRStopMultiple <= 0 || InpRewardRisk <= 0)
   {
      Print("Invalid risk/position inputs. Risk must be >0 and <=1% for this research build.");
      return INIT_PARAMETERS_INCORRECT;
   }
   bool ok = true;
   if(InpTradeGold) ok = InitSymbol(0, InpGoldSymbol) && ok;
   if(InpTradeBitcoin) ok = InitSymbol(1, InpBitcoinSymbol) && ok;
   if(!ok) return INIT_FAILED;

   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(InpDeviationPoints);
   RefreshDailyRisk();
   EventSetTimer(1);
   Print("Pip Dominion Tick Scalper loaded. New entries are DISABLED by default. ",
         "Run Strategy Tester/demo first; enable InpAllowNewEntries only after review.");
   return INIT_SUCCEEDED;
}

void OnTick()
{
   // React to incoming chart ticks; the timer also services the second symbol.
   RefreshDailyRisk();
   EvaluateSymbol(0, InpTradeGold);
   EvaluateSymbol(1, InpTradeBitcoin);
}

void OnTimer()
{
   RefreshDailyRisk();
   EvaluateSymbol(0, InpTradeGold);
   EvaluateSymbol(1, InpTradeBitcoin);
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   for(int i=0; i<2; i++)
   {
      if(states[i].atrHandle != INVALID_HANDLE) IndicatorRelease(states[i].atrHandle);
      if(states[i].fastHandle != INVALID_HANDLE) IndicatorRelease(states[i].fastHandle);
      if(states[i].slowHandle != INVALID_HANDLE) IndicatorRelease(states[i].slowHandle);
   }
}
//+------------------------------------------------------------------+
