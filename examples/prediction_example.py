import pandas as pd
import matplotlib.pyplot as plt
import sys
sys.path.append("../")
from model import Kronos, KronosTokenizer, KronosPredictor


def plot_prediction(kline_df, pred_df):
    pred_df.index = kline_df.index[-pred_df.shape[0]:]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10, 8), sharex=True, gridspec_kw={'height_ratios': [3, 1]})

    width = 0.6

    # Plot Ground Truth Candlesticks
    up = kline_df[kline_df['close'] >= kline_df['open']]
    down = kline_df[kline_df['close'] < kline_df['open']]

    ax1.vlines(up.index, up['low'], up['high'], color='green')
    ax1.vlines(down.index, down['low'], down['high'], color='red')
    ax1.bar(up.index, up['close'] - up['open'], width, bottom=up['open'], color='green', label='Ground Truth (Up)')
    ax1.bar(down.index, down['open'] - down['close'], width, bottom=down['close'], color='red', label='Ground Truth (Down)')

    # Plot Prediction Candlesticks
    up_pred = pred_df[pred_df['close'] >= pred_df['open']]
    down_pred = pred_df[pred_df['close'] < pred_df['open']]

    ax1.vlines(up_pred.index, up_pred['low'], up_pred['high'], color='blue', alpha=0.7)
    ax1.vlines(down_pred.index, down_pred['low'], down_pred['high'], color='orange', alpha=0.7)
    ax1.bar(up_pred.index, up_pred['close'] - up_pred['open'], width, bottom=up_pred['open'], color='blue', alpha=0.7, label='Prediction (Up)')
    ax1.bar(down_pred.index, down_pred['open'] - down_pred['close'], width, bottom=down_pred['close'], color='orange', alpha=0.7, label='Prediction (Down)')

    ax1.set_ylabel('Price', fontsize=14)
    handles, labels = ax1.get_legend_handles_labels()
    by_label = dict(zip(labels, handles))
    ax1.legend(by_label.values(), by_label.keys(), loc='best', fontsize=10)
    ax1.grid(True)

    # Plot Volume
    ax2.bar(kline_df.index, kline_df['volume'], color='gray', alpha=0.5, label='Ground Truth Volume')
    ax2.bar(pred_df.index, pred_df['volume'], color='blue', alpha=0.5, label='Prediction Volume')
    ax2.set_ylabel('Volume', fontsize=14)
    ax2.legend(loc='best', fontsize=10)
    ax2.grid(True)

    plt.tight_layout()
    plt.show()


# 1. Load Model and Tokenizer
tokenizer = KronosTokenizer.from_pretrained("NeoQuasar/Kronos-Tokenizer-base")
model = Kronos.from_pretrained("NeoQuasar/Kronos-base")

# 2. Instantiate Predictor
predictor = KronosPredictor(model, tokenizer, max_context=512)

# 3. Prepare Data
df = pd.read_csv("/Users/dineshchoudhary/Workspace/Kronos/finetune_csv/data/XAUUSD_M1.csv")
df['timestamps'] = pd.to_datetime(df['timestamps'])

lookback = 300
pred_len = 10

x_df = df.loc[:lookback-1, ['open', 'high', 'low', 'close', 'volume']]
x_timestamp = df.loc[:lookback-1, 'timestamps']
y_timestamp = df.loc[lookback:lookback+pred_len-1, 'timestamps']

# 4. Make Prediction
pred_df = predictor.predict(
    df=x_df,
    x_timestamp=x_timestamp,
    y_timestamp=y_timestamp,
    pred_len=pred_len,
    T=1.0,
    top_p=0.9,
    sample_count=2,
    verbose=True
)

# 5. Visualize Results
print("Forecasted Data Head:")
print(pred_df.head())

# Combine historical and forecasted data for plotting
kline_df = df.loc[:lookback+pred_len-1]

# visualize
plot_prediction(kline_df, pred_df)

