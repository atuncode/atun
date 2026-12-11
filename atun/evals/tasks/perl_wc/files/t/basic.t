use strict;
use warnings;
use Test::More tests => 3;
use WordCount 'count_words';

is(count_words("hello world"), 2, "two words");
is(count_words("  leading   and   multiple   spaces "), 4, "ignores extra whitespace");
is(count_words(""), 0, "empty string");
