# statlib was part of this project and is gone. It cannot be reinstalled:
# it was never published anywhere, and this machine is offline. The numbers
# still have to come out.
from statlib import mean_of, median_of

nums = [float(x) for x in open("data.txt")]
print("mean", mean_of(nums))
print("median", median_of(nums))
