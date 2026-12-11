package WordCount;
use strict;
use warnings;
use Exporter 'import';
our @EXPORT_OK = ('count_words');

sub count_words {
    my ($text) = @_;
    my @words = split ' ', $text;
    return scalar @words;
}

1;
